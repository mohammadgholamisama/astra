package handlers

import (
	"context"
	"encoding/json"
	"fmt"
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
	if socket == "" || grant == "" {
		t.Skip("requires an isolated Redis socket and a grant issued by Astra")
	}
	rdb := redis.NewClient(&redis.Options{Network: "unix", Addr: socket})
	defer rdb.Close()
	app := fiber.New()
	RegisterSubQuality(app, rdb, "integration-test-key")

	send := func(token, device string, ping, jitter int, want int) {
		t.Helper()
		body := fmt.Sprintf(`{"device":"%s","samples":[{"host":"www.Node.Example.","port":443,"sni":"edge.example","ping_ms":%d,"jitter_ms":%d}]}`, device, ping, jitter)
		req := httptest.NewRequest("POST", "/api/v1/sub-quality", strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+token)
		req.Header.Set("Content-Type", "application/json")
		resp, err := app.Test(req)
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		if resp.StatusCode != want {
			t.Fatalf("got status %d, want %d", resp.StatusCode, want)
		}
	}

	send("invalid", strings.Repeat("1", 32), 15, 5, 401)
	send(grant, strings.Repeat("1", 32), 120, 10, 204)
	send(grant, strings.Repeat("1", 32), 100, 8, 204)
	send(grant, strings.Repeat("2", 32), 200, 12, 204)

	ctx := context.Background()
	hour := time.Now().Unix() / 3600
	if err := publishSubQuality(ctx, rdb, hour); err != nil {
		t.Fatal(err)
	}
	var scores map[string]float64
	raw, err := rdb.Get(ctx, subQualityKey).Bytes()
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, &scores); err != nil {
		t.Fatal(err)
	}
	if score := scores["node.example|443|edge.example"]; len(scores) != 1 || score != 170 {
		t.Fatalf("expected one score with ping 150 + 2*jitter 10; got %v", scores)
	}
}
