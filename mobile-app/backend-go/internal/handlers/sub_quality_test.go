package handlers

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/gofiber/fiber/v2"
	"github.com/redis/go-redis/v9"
)

func TestSubscriptionQualityRedis(t *testing.T) {
	socket := os.Getenv("QUALITY_TEST_REDIS_SOCKET")
	grant := os.Getenv("QUALITY_TEST_ASTRA_GRANT")
	proof := os.Getenv("QUALITY_TEST_ASTRA_PROOF")
	if socket == "" || grant == "" || proof == "" {
		t.Skip("requires an isolated Redis socket and a grant issued by Astra")
	}
	rdb := redis.NewClient(&redis.Options{Network: "unix", Addr: socket})
	defer rdb.Close()
	app := fiber.New()
	app.Use(func(c *fiber.Ctx) error {
		c.Context().SetRemoteAddr(&net.TCPAddr{IP: net.IPv4(127, 0, 0, 1)})
		return c.Next()
	})
	RegisterSubQuality(app, rdb, "integration-test-key")

	send := func(token, device, endpointProof, batchID, operator string, ping, jitter int, want int) {
		t.Helper()
		body := fmt.Sprintf(`{"device":"%s","batch_id":"%s","run_id":"12345678-0000-0000-0000-000000000001","selected":3,"eligible":2,"measured":2,"samples":[{"operator":"%s","proof":"%s","ping_ms":%d,"jitter_ms":%d,"loss_pct":2}]}`, device, batchID, operator, endpointProof, ping, jitter)
		req := httptest.NewRequest("POST", "/api/v1/sub-quality", strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+token)
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("X-Real-IP", "80.66.176.1")
		resp, err := app.Test(req)
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		if resp.StatusCode != want {
			t.Fatalf("got status %d, want %d", resp.StatusCode, want)
		}
	}

	send("invalid", strings.Repeat("1", 32), proof, "", "tci", 15, 5, 401)
	send(grant, strings.Repeat("1", 32), "", "", "tci", 15, 5, 403)
	send(grant, strings.Repeat("1", 32), proof+"0", "", "tci", 15, 5, 403)
	send(grant, strings.Repeat("1", 32), proof, "", "tci", 120, 10, 204)
	send(grant, strings.Repeat("1", 32), proof, "12345678-0000-0000-0000-000000000002", "tci", 100, 8, 204)
	send(grant, strings.Repeat("2", 32), proof, "", "tci", 200, 12, 204)

	send(grant, strings.Repeat("1", 32), proof, "12345678-0000-0000-0000-000000000002", "tci", 100, 8, 204)
	ctx := context.Background()
	reports := rdb.ZCard(ctx, subQualityKey+":recent").Val()
	if reports != 3 {
		t.Fatalf("expected 3 unique receipts after retry, got %d", reports)
	}
	hour := time.Now().Unix() / 3600
	if err := publishSubQuality(ctx, rdb, hour, false); err != nil {
		t.Fatal(err)
	}
	if rdb.Exists(ctx, qualityDirectory(hour)).Val() != 1 {
		t.Fatal("snapshot of an open hour discarded its observations")
	}
	if err := publishSubQuality(ctx, rdb, hour, true); err != nil {
		t.Fatal(err)
	}
	var scores map[string]qualityRank
	raw, err := rdb.Get(ctx, subQualityRankKey).Bytes()
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, &scores); err != nil {
		t.Fatal(err)
	}
	if len(scores) != 2 {
		t.Fatalf("expected global and TCI measurements, got %d", len(scores))
	}
	fingerprint := os.Getenv("QUALITY_TEST_ASTRA_FINGERPRINT")
	for _, key := range []string{fingerprint, "tci:" + fingerprint} {
		rank := scores[key]
		if rank.Ping != 150 || rank.Jitter == nil || *rank.Jitter != 10 {
			t.Fatalf("expected ping 150 and jitter 10 for %q, got %+v", key, rank)
		}
	}
	// Two devices use the same subscription and source IP. The explicit
	// physical carrier and the current report IP must stay independent.
	legacyKey := hmac.New(sha256.New, []byte("integration-test-key"))
	fmt.Fprintf(legacyKey, "v2plus-network:%s:80.66.176.1", strings.SplitN(grant, ".", 2)[0])
	if err := rdb.Set(ctx, subQualityKey+":network:"+hex.EncodeToString(legacyKey.Sum(nil)), "rightel", time.Hour).Err(); err != nil {
		t.Fatal(err)
	}
	send(grant, strings.Repeat("3", 32), proof, "", "rightel", 130, 9, 204)
	send(grant, strings.Repeat("4", 32), proof, "", "auto", 160, 12, 204)
	recent := rdb.ZRange(ctx, subQualityKey+":recent", 0, -1).Val()
	devices := map[string]bool{}
	for _, raw := range recent {
		var event []json.RawMessage
		if err := json.Unmarshal([]byte(raw), &event); err != nil {
			t.Fatal(err)
		}
		var operator, device string
		if json.Unmarshal(event[1], &device) != nil || json.Unmarshal(event[2], &operator) != nil {
			t.Fatal("invalid quality receipt")
		}
		devices[device] = true
	}
	if len(devices) != 2 {
		t.Fatalf("same subscription reports did not retain both devices: %v", devices)
	}

}

type fixedQualityASN struct{}

func (fixedQualityASN) Lookup(_ net.IP, record any) error {
	*record.(*qualityASNRecord) = qualityASNRecord{Number: 43754, Organization: "Asiatech"}
	return nil
}

func TestQualityNetworkUsesASNForUnlistedISP(t *testing.T) {
	got := resolveQualityNetwork(fixedQualityASN{}, "8.8.8.8", false)
	if got.source != "asn" || got.organization != "Asiatech" || got.index != 0 {
		t.Fatalf("unlisted organization lost: %+v", got)
	}
	for _, ip := range []string{"127.0.0.1", "192.168.1.1", "invalid"} {
		if got := resolveQualityNetwork(fixedQualityASN{}, ip, false); got.source != "unknown" {
			t.Fatalf("invalid client IP attributed: %+v", got)
		}
	}
	if got := resolveQualityNetwork(fixedQualityASN{}, "8.8.8.8", true); got.source != "unknown" {
		t.Fatalf("VPN path attributed: %+v", got)
	}
}
