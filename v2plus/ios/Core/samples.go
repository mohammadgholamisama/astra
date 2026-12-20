package main

import (
	"io"
	"math"
	"net/http"
	"sort"
	"strings"
	"time"
)

func milliseconds(ns int64) int { return max(1, int(math.Round(float64(ns)/1e6))) }
func evaluate(samples []int64, firstLatency int64) (median, jitter, loss, worst int) {
	var good []int64
	var delta int64
	pairs := 0
	for i, v := range samples {
		if v <= 0 {
			continue
		}
		good = append(good, v)
		if i > 0 && samples[i-1] > 0 {
			d := v - samples[i-1]
			delta += max(d, -d)
			pairs++
		}
	}
	failed := len(samples) - len(good)
	if len(good) == 0 {
		good = append(good, firstLatency)
	}
	loss = int(math.Round(100 * float64(failed) / float64(failed+len(good))))
	jitter = -1
	if pairs > 0 {
		jitter = int(math.Round(float64(delta) / float64(pairs) / 1e6))
	}
	sort.Slice(good, func(i, j int) bool { return good[i] < good[j] })
	n := len(good)
	return milliseconds((good[(n-1)/2] + good[n/2]) / 2), jitter, loss, milliseconds(good[n-1])
}

const traceURL = "https://cp.cloudflare.com/cdn-cgi/trace"

func validResponse(resp *http.Response, url string, payload bool) bool {
	if resp.TLS == nil {
		return false
	}
	if payload {
		webp := strings.HasSuffix(url, ".webp")
		kind, _, _ := strings.Cut(resp.Header.Get("Content-Type"), ";")
		if webp {
			if (resp.StatusCode != 200 && resp.StatusCode != 206) || kind != "image/webp" {
				return false
			}
		} else if resp.StatusCode != 200 || kind != "application/octet-stream" {
			return false
		}
		var data [16384]byte
		if _, err := io.ReadFull(resp.Body, data[:]); err != nil {
			return false
		}
		return !webp || (string(data[:4]) == "RIFF" && string(data[8:12]) == "WEBP")
	}
	if url != traceURL {
		return resp.StatusCode == 204
	}
	b, err := io.ReadAll(io.LimitReader(resp.Body, 2048))
	return err == nil && resp.StatusCode == 200 && strings.Contains(string(b), "ip=") && strings.Contains(string(b), "loc=")
}

type observation struct {
	latency int64
	elapsed time.Duration
}
