package main

import (
	"context"
	"sync"
	"time"
)

const defaultProbeTimeoutMS = 5000

type probeRequest func(context.Context, string, bool) observation

func firstReachableEndpoint(parent context.Context, budget time.Duration, request probeRequest) (string, observation) {
	endpoints := []string{
		"https://www.gstatic.com/generate_204",
		"https://cp.cloudflare.com/generate_204",
		"https://www.google.com/generate_204",
		traceURL,
	}
	type candidate struct {
		url   string
		value observation
	}
	attempts := make(chan candidate, len(endpoints))
	// All fallback endpoints share one deadline, so unreachable routes do
	// not consume an extra timeout for each endpoint.
	race, stop := context.WithTimeout(parent, budget)
	defer stop()
	var workers sync.WaitGroup
	for i, url := range endpoints {
		workers.Add(1)
		go func(i int, url string) {
			defer workers.Done()
			timer := time.NewTimer(time.Duration(i) * 150 * time.Millisecond)
			defer timer.Stop()
			select {
			case <-race.Done():
				attempts <- candidate{}
				return
			case <-timer.C:
			}
			attempts <- candidate{url, request(race, url, false)}
		}(i, url)
	}
	for range endpoints {
		result := <-attempts
		if result.value.latency > 0 {
			stop()
			workers.Wait()
			return result.url, result.value
		}
	}
	workers.Wait()
	return "", observation{}
}

func runProbe(ctx context.Context, budget time.Duration, quick bool, request probeRequest, country func(context.Context) [2]int) [8]int {
	endpoint, initial := firstReachableEndpoint(ctx, budget, request)
	if endpoint == "" {
		// Jitter, transfer and exit-country probes require a successful ping.
		return [8]int{-1, -1, 100, -1, -1, -1}
	}
	first := milliseconds(initial.elapsed.Nanoseconds())
	if quick {
		return [8]int{first, -1, 0, -1}
	}

	// Once a connection has responded, repeated requests have a shorter
	// deadline while retaining extra time for genuinely slow connections.
	sampleBudget := min(budget, max(2500*time.Millisecond, 2*initial.elapsed+500*time.Millisecond))
	timedRequest := func(url string, payload bool) observation {
		sampleContext, cancel := context.WithTimeout(ctx, sampleBudget)
		defer cancel()
		return request(sampleContext, url, payload)
	}
	samples := make([]int64, 0, 5)
	failures := 0
	for i := 0; i < 5; i++ {
		select {
		case <-ctx.Done():
			samples = append(samples, 0)
			failures++
		case <-time.After(70 * time.Millisecond):
			value := timedRequest(endpoint, false).latency
			samples = append(samples, value)
			if value <= 0 {
				failures++
			}
		}
		if failures > 1 {
			break
		}
	}
	median, jitter, loss, worst := evaluate(samples, initial.latency)
	if failures > 1 || ctx.Err() != nil {
		return [8]int{median, jitter, loss, -1, first, worst}
	}
	transfer := -1
	for _, url := range []string{"https://speed.cloudflare.com/__down?bytes=16384", "https://www.gstatic.com/webp/gallery/1.webp"} {
		if result := timedRequest(url, true); result.elapsed > 0 {
			transfer = milliseconds(result.elapsed.Nanoseconds())
			break
		}
		if ctx.Err() != nil {
			break
		}
	}
	if transfer < 0 {
		return [8]int{median, jitter, loss, -1, first, worst}
	}
	exit := country(ctx)
	return [8]int{median, jitter, loss, transfer, first, worst, exit[0], exit[1]}
}
