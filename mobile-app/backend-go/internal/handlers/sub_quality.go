package handlers

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"log"
	"strconv"
	"strings"
	"time"

	"github.com/gofiber/fiber/v2"
	"github.com/redis/go-redis/v9"
)

const subQualityKey = "astra:sub-quality:v1"
const qualityShards = 128
const qualityIDBytes = 12

// Limit the authenticated scope and save the batch in one Redis round trip.
var storeQualityBatch = redis.NewScript(`
local count = redis.call('INCR', KEYS[1])
if count == 1 then
    redis.call('EXPIRE', KEYS[1], 120)
end
if count > 30 then
    return 0
end
local last_sample_arg = 2 + tonumber(ARGV[2])
redis.call('HSET', KEYS[2], unpack(ARGV, 3, last_sample_arg))
redis.call('HSET', KEYS[3], unpack(ARGV, last_sample_arg + 1))
redis.call('EXPIREAT', KEYS[2], ARGV[1])
redis.call('EXPIREAT', KEYS[3], ARGV[1])
return 1
`)

type qualitySample struct {
	Proof  string `json:"proof"`
	Ping   int    `json:"ping_ms"`
	Jitter *int   `json:"jitter_ms"`
	Loss   *int   `json:"loss_pct"`
}

type qualityBatch struct {
	Device  string          `json:"device"`
	Samples []qualitySample `json:"samples"`
}

func verifiedQualityEndpoint(proof, scope, secret string) string {
	encoded, signature, ok := strings.Cut(proof, ".")
	if !ok || len(signature) != 32 || len(encoded) > 768 {
		return ""
	}
	fp, err := base64.RawURLEncoding.DecodeString(encoded)
	if err != nil || len(fp) == 0 {
		return ""
	}
	mac := hmac.New(sha256.New, []byte(secret))
	fmt.Fprintf(mac, "v2plus-endpoint:%s:%s", scope, fp)
	if !hmac.Equal([]byte(signature), []byte(hex.EncodeToString(mac.Sum(nil)[:16]))) {
		return ""
	}
	return string(fp)
}

func qualityGrant(raw, secret string, now time.Time) string {
	scope, rest, ok := strings.Cut(raw, ".")
	exp, signature, signed := strings.Cut(rest, ".")
	if !ok || !signed || len(scope) != 32 || len(signature) != 64 || len(exp) > 12 {
		return ""
	}
	if _, err := hex.DecodeString(scope); err != nil {
		return ""
	}
	expiry, err := strconv.ParseInt(exp, 10, 64)
	if err != nil || expiry <= now.Unix() || expiry > now.Add(31*24*time.Hour).Unix() {
		return ""
	}
	mac := hmac.New(sha256.New, []byte(secret))
	fmt.Fprintf(mac, "v2plus-grant:%s.%s", scope, exp)
	if !hmac.Equal([]byte(signature), []byte(hex.EncodeToString(mac.Sum(nil)))) {
		return ""
	}
	return scope
}

func qualityBucket(hour int64, shard int) string {
	return fmt.Sprintf("%s:raw2:%d:%d", subQualityKey, hour, shard)
}

func qualityDirectory(hour int64) string {
	return fmt.Sprintf("%s:endpoints:%d", subQualityKey, hour)
}

func RegisterSubQuality(app *fiber.App, rdb *redis.Client, secret string) {
	app.Post("/api/v1/sub-quality", func(c *fiber.Ctx) error {
		now := time.Now()
		scope := qualityGrant(strings.TrimPrefix(c.Get("Authorization"), "Bearer "), secret, now)
		if scope == "" {
			return c.SendStatus(fiber.StatusUnauthorized)
		}
		if len(c.Body()) > 128*1024 {
			return c.SendStatus(fiber.StatusRequestEntityTooLarge)
		}
		var req qualityBatch
		if err := c.BodyParser(&req); err != nil || len(req.Device) != 32 || len(req.Samples) == 0 || len(req.Samples) > 100 {
			return c.SendStatus(fiber.StatusBadRequest)
		}
		if _, err := hex.DecodeString(req.Device); err != nil {
			return c.SendStatus(fiber.StatusBadRequest)
		}

		ctx, cancel := context.WithTimeout(c.UserContext(), 2*time.Second)
		defer cancel()
		rateKey := subQualityKey + ":rate:" + scope + ":" + strconv.FormatInt(now.Unix()/60, 10)
		hour := now.Unix() / 3600
		device := sha256.Sum256([]byte(scope + ":" + req.Device))
		shard := int(device[0]) % qualityShards
		args := make([]any, 0, 2+4*len(req.Samples))
		args = append(args, (hour+1)*3600+900, 2*len(req.Samples))
		endpoints := make(map[string]string, len(req.Samples))
		for _, sample := range req.Samples {
			fp := verifiedQualityEndpoint(sample.Proof, scope, secret)
			if fp == "" {
				return c.SendStatus(fiber.StatusForbidden)
			}
			if (sample.Ping != -1 && (sample.Ping < 1 || sample.Ping > 60000)) ||
				(sample.Jitter != nil && (*sample.Jitter < 0 || *sample.Jitter > 60000)) ||
				(sample.Loss != nil && (*sample.Loss < 0 || *sample.Loss > 100)) {
				return c.SendStatus(fiber.StatusBadRequest)
			}
			digest := sha256.Sum256([]byte(fp))
			id := string(digest[:qualityIDBytes])
			endpoints[id] = fp

			var value [5]byte
			if sample.Ping > 0 {
				binary.BigEndian.PutUint16(value[:2], uint16(sample.Ping))
			}
			binary.BigEndian.PutUint16(value[2:4], 65535)
			if sample.Jitter != nil && sample.Ping > 0 {
				binary.BigEndian.PutUint16(value[2:4], uint16(*sample.Jitter))
			}
			value[4] = 255
			if sample.Loss != nil {
				value[4] = byte(*sample.Loss)
			}
			args = append(args, id+string(device[:qualityIDBytes]), string(value[:]))
		}
		for id, fp := range endpoints {
			args = append(args, id, fp)
		}
		keys := []string{rateKey, qualityBucket(hour, shard), qualityDirectory(hour)}
		saved, err := storeQualityBatch.Run(ctx, rdb, keys, args...).Int()
		if err != nil {
			return c.SendStatus(fiber.StatusServiceUnavailable)
		}
		if saved == 0 {
			return c.SendStatus(fiber.StatusTooManyRequests)
		}
		return c.SendStatus(fiber.StatusNoContent)
	})
}

type qualityTotals struct {
	ping, jitter, good, jitterCount, failed, loss, lossCount int64
}

func (t *qualityTotals) add(raw string) {
	if len(raw) != 5 {
		return
	}
	data := []byte(raw)
	ping := binary.BigEndian.Uint16(data[:2])
	if ping == 0 {
		t.failed++
		return
	}
	t.good++
	t.ping += int64(ping)
	if jitter := binary.BigEndian.Uint16(data[2:4]); jitter != 65535 {
		t.jitter += int64(jitter)
		t.jitterCount++
	}
	if data[4] <= 100 {
		t.loss += int64(data[4])
		t.lossCount++
	}
}

func publishSubQuality(ctx context.Context, rdb *redis.Client, hour int64) error {
	endpoints, err := rdb.HGetAll(ctx, qualityDirectory(hour)).Result()
	if err != nil || len(endpoints) == 0 {
		return err
	}
	totals := make(map[string]*qualityTotals)
	for shard := 0; shard < qualityShards; shard++ {
		// Closed buckets are immutable. Redis can repeat a field during HSCAN.
		seen := make(map[string]struct{})
		key := qualityBucket(hour, shard)
		var cursor uint64
		for {
			page, next, err := rdb.HScan(ctx, key, cursor, "*", 2048).Result()
			if err != nil {
				return err
			}
			for i := 0; i+1 < len(page); i += 2 {
				field := page[i]
				if _, exists := seen[field]; exists {
					continue
				}
				seen[field] = struct{}{}
				if len(field) != 2*qualityIDBytes {
					continue
				}
				fp, exists := endpoints[field[:qualityIDBytes]]
				if !exists {
					continue
				}
				if totals[fp] == nil {
					totals[fp] = &qualityTotals{}
				}
				totals[fp].add(page[i+1])
			}
			cursor = next
			if cursor == 0 {
				break
			}
		}
	}
	scores := make(map[string]float64, len(totals))
	for fp, t := range totals {
		if t.good == 0 {
			scores[fp] = 999999
			continue
		}
		jitter := 0.0
		if t.jitterCount > 0 {
			jitter = float64(t.jitter) / float64(t.jitterCount)
		}
		failureRate := float64(t.failed) / float64(t.good+t.failed)
		loss := 0.0
		if t.lossCount > 0 {
			loss = float64(t.loss) / float64(t.lossCount)
		}
		scores[fp] = float64(t.ping)/float64(t.good) + 2*jitter + 2500*failureRate + 10*loss
	}
	raw, err := json.Marshal(scores)
	if err != nil {
		return err
	}
	if err := rdb.Set(ctx, subQualityKey, raw, 2*time.Hour).Err(); err != nil {
		return err
	}
	keys := []string{qualityDirectory(hour)}
	for shard := 0; shard < qualityShards; shard++ {
		keys = append(keys, qualityBucket(hour, shard))
	}
	if err := rdb.Unlink(ctx, keys...).Err(); err != nil {
		log.Printf("subscription quality cleanup: %v", err)
	}
	return nil
}

func RunSubQuality(ctx context.Context, rdb *redis.Client) {
	lastHour := int64(-1)
	for {
		now := time.Now()
		// Give requests admitted just before the hour time to finish writing.
		hour := now.Add(-10*time.Second).Unix()/3600 - 1
		delay := time.Until(time.Unix((hour+2)*3600+10, 0))
		if hour > lastHour {
			runCtx, cancel := context.WithTimeout(ctx, 4*time.Minute)
			err := publishSubQuality(runCtx, rdb, hour)
			cancel()
			if err != nil {
				log.Printf("subscription quality aggregation: %v", err)
				delay = time.Minute
			} else {
				lastHour = hour
			}
		}
		timer := time.NewTimer(delay)
		select {
		case <-timer.C:
		case <-ctx.Done():
			timer.Stop()
			return
		}
	}
}
