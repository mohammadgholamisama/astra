package main

import (
	"context"
	"net"
	"sync/atomic"
	"testing"
	"time"
)

func TestFailedPingSkipsQualityStages(t *testing.T) {
	var firstAttempts atomic.Int32
	var extras atomic.Int32
	request := func(ctx context.Context, _ string, payload bool) observation {
		if payload {
			extras.Add(1)
		}
		firstAttempts.Add(1)
		<-ctx.Done()
		return observation{}
	}
	start := time.Now()
	result := runProbe(context.Background(), 500*time.Millisecond, false, request, func(context.Context) [2]int {
		extras.Add(1)
		return [2]int{}
	})
	if result != [8]int{-1, -1, 100, -1, -1, -1} {
		t.Fatalf("failed ping must return failed metric immediately: %v", result)
	}
	if firstAttempts.Load() != 4 || extras.Load() != 0 {
		t.Fatalf("unexpected stage requests: initial=%d extras=%d", firstAttempts.Load(), extras.Load())
	}
	if elapsed := time.Since(start); elapsed > 1500*time.Millisecond {
		t.Fatalf("first stage exceeded shared deadline: %v", elapsed)
	}
	t.Logf("all unreachable endpoints rejected in %v", time.Since(start))
}

func TestSuccessfulPingKeepsFullQualitySamples(t *testing.T) {
	var ping, transfer, country atomic.Int32
	request := func(_ context.Context, _ string, payload bool) observation {
		if payload {
			transfer.Add(1)
			return observation{latency: int64(time.Millisecond), elapsed: 40 * time.Millisecond}
		}
		n := ping.Add(1)
		return observation{latency: int64(time.Duration(10+n) * time.Millisecond), elapsed: 80 * time.Millisecond}
	}
	result := runProbe(context.Background(), time.Second, false, request, func(context.Context) [2]int {
		country.Add(1)
		return [2]int{'D', 'E'}
	})
	if ping.Load() != 6 || transfer.Load() != 1 || country.Load() != 1 {
		t.Fatalf("wrong measurement count: ping=%d transfer=%d country=%d", ping.Load(), transfer.Load(), country.Load())
	}
	if result[0] != 14 || result[1] != 1 || result[2] != 0 || result[3] != 40 || result[4] != 80 || result[5] != 16 || result[6] != 'D' || result[7] != 'E' {
		t.Fatalf("incorrect measured metrics: %v", result)
	}
}

func TestUnstablePingSkipsTransferAndCountry(t *testing.T) {
	var attempts atomic.Int32
	request := func(_ context.Context, _ string, payload bool) observation {
		if payload {
			t.Error("must not measure transfer after repeated failed samples")
		}
		if attempts.Add(1) == 1 {
			return observation{latency: int64(100 * time.Millisecond), elapsed: 200 * time.Millisecond}
		}
		return observation{}
	}
	result := runProbe(context.Background(), time.Second, false, request, func(context.Context) [2]int {
		t.Error("must not measure country after failed stability check")
		return [2]int{}
	})
	if attempts.Load() != 3 || result[1] != -1 || result[3] != -1 || result[2] < 50 {
		t.Fatalf("incorrect incomplete measurement: attempts=%d result=%v", attempts.Load(), result)
	}
}

func TestBlackholeRouteUsesSinglePingDeadline(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	done := make(chan struct{})
	defer close(done)
	go func() {
		for {
			connection, err := listener.Accept()
			if err != nil {
				return
			}
			go func() {
				defer connection.Close()
				<-done
			}()
		}
	}()
	link := "vless://00000000-0000-4000-8000-000000000001@" + listener.Addr().String() + "?security=none&type=tcp"
	start := time.Now()
	result := measure(link, defaultProbeTimeoutMS)
	elapsed := time.Since(start)
	if result != [8]int{-1, -1, 100, -1, -1, -1} {
		t.Fatalf("wrong result for unresponsive server: %v", result)
	}
	if elapsed > 7*time.Second {
		t.Fatalf("failed route exceeded single ping deadline: %v", elapsed)
	}
	t.Logf("real unresponsive VLESS connection stopped after %v", elapsed)
}

func TestCancelInFlightMeasurement(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	done := make(chan struct{})
	go func() {
		measure("vless://00000000-0000-4000-8000-000000000001@"+listener.Addr().String()+"?security=none&type=tcp", 10000)
		close(done)
	}()
	listener.(*net.TCPListener).SetDeadline(time.Now().Add(3 * time.Second))
	conn, err := listener.Accept()
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	VPCancelProbes()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("probe ignored cancellation")
	}
	if batchContext.Err() != nil {
		t.Fatal("next run is cancelled")
	}
}
