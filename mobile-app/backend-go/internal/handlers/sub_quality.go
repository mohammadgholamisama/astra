package handlers

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"log"
	"net"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/gofiber/fiber/v2"
	"github.com/redis/go-redis/v9"
)

const subQualityKey = "astra:sub-quality:v1"
const qualityShards = 16

var endpointName = regexp.MustCompile(`^[a-z0-9._-]{1,253}$`)

// Limit the authenticated scope and save the batch in one Redis round trip.
var storeQualityBatch = redis.NewScript(`
local count = redis.call('INCR', KEYS[1])
if count == 1 then
    redis.call('EXPIRE', KEYS[1], 120)
end
if count > 30 then
    return 0
end
redis.call('HSET', KEYS[2], unpack(ARGV, 2))
redis.call('EXPIREAT', KEYS[2], ARGV[1])
return 1
`)

type qualitySample struct {
	Host   string `json:"host"`
	Port   int    `json:"port"`
	SNI    string `json:"sni"`
	Ping   int    `json:"ping_ms"`
	Jitter *int   `json:"jitter_ms"`
}

type qualityBatch struct {
	Device  string          `json:"device"`
	Samples []qualitySample `json:"samples"`
}

func normalizeQualityHost(raw string) string {
	name := strings.ToLower(strings.TrimSpace(raw))
	name = strings.TrimSuffix(strings.Trim(name, "[]"), ".")
	return strings.TrimPrefix(name, "www.")
}

func validQualityHost(value string) bool {
	return endpointName.MatchString(value) || net.ParseIP(value) != nil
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
	return fmt.Sprintf("%s:raw:%d:%d", subQualityKey, hour, shard)
}

func RegisterSubQuality(app *fiber.App, rdb *redis.Client, secret string) {
	app.Post("/api/v1/sub-quality", func(c *fiber.Ctx) error {
		now := time.Now()
		scope := qualityGrant(strings.TrimPrefix(c.Get("Authorization"), "Bearer "), secret, now)
		if scope == "" {
			return c.SendStatus(fiber.StatusUnauthorized)
		}
		if len(c.Body()) > 64*1024 {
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
		args := make([]any, 1, 1+2*len(req.Samples))
		args[0] = (hour + 3) * 3600
		for _, sample := range req.Samples {
			host, sni := normalizeQualityHost(sample.Host), normalizeQualityHost(sample.SNI)
			if !validQualityHost(host) || (sni != "" && !validQualityHost(sni)) || sample.Port < 1 || sample.Port > 65535 ||
				(sample.Ping != -1 && (sample.Ping < 1 || sample.Ping > 60000)) ||
				(sample.Jitter != nil && (*sample.Jitter < 0 || *sample.Jitter > 60000)) {
				return c.SendStatus(fiber.StatusBadRequest)
			}
			fp := fmt.Sprintf("%s|%d|%s", host, sample.Port, sni)
			key := fmt.Sprintf("%s|%x", fp, device[:16])
			jitter := -1
			if sample.Jitter != nil && sample.Ping > 0 {
				jitter = *sample.Jitter
			}
			args = append(args, key, fmt.Sprintf("%d,%d", sample.Ping, jitter))
		}
		saved, err := storeQualityBatch.Run(ctx, rdb, []string{rateKey, qualityBucket(hour, shard)}, args...).Int()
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
	ping, jitter, good, jitterCount, failed int64
}

func (t *qualityTotals) add(raw string) {
	pingRaw, jitterRaw, _ := strings.Cut(raw, ",")
	ping, err := strconv.ParseInt(pingRaw, 10, 64)
	if err != nil {
		return
	}
	if ping <= 0 {
		t.failed++
		return
	}
	t.good++
	t.ping += ping
	if jitter, err := strconv.ParseInt(jitterRaw, 10, 64); err == nil && jitter >= 0 {
		t.jitter += jitter
		t.jitterCount++
	}
}

func publishSubQuality(ctx context.Context, rdb *redis.Client, hour int64) error {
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
				end := strings.LastIndexByte(field, '|')
				if end < 0 {
					continue
				}
				fp := field[:end]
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
		scores[fp] = float64(t.ping)/float64(t.good) + 2*jitter + 2500*failureRate
	}
	raw, err := json.Marshal(scores)
	if err != nil {
		return err
	}
	return rdb.Set(ctx, subQualityKey, raw, 2*time.Hour).Err()
}

func RunSubQuality(ctx context.Context, rdb *redis.Client) {
	lastHour := int64(-1)
	for {
		now := time.Now()
		// Give requests admitted just before the hour time to finish writing.
		hour := now.Add(-10*time.Second).Unix()/3600 - 1
		delay := time.Until(time.Unix((hour+2)*3600+10, 0))
		if hour > lastHour {
			runCtx, cancel := context.WithTimeout(ctx, 2*time.Minute)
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
