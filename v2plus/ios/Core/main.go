package main

// #include <stdlib.h>
import "C"
import (
	"context"
	"encoding/json"
	xn "github.com/xtls/xray-core/common/net"
	"github.com/xtls/xray-core/core"
	_ "github.com/xtls/xray-core/main/distro/all"
	"net"
	"net/http"
	"net/http/httptrace"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"
	"unsafe"
)

var live *core.Instance
var mu sync.Mutex

func start(link string, fd int) (*core.Instance, error) {
	return startWithProxy(link, fd, false)
}

func startWithProxy(link string, fd int, proxy bool) (*core.Instance, error) {
	out, err := outbound(link)
	if err != nil {
		return nil, err
	}
	cfg := M{"log": M{"loglevel": "none"}, "outbounds": []M{out}}
	var inputs []M
	if proxy {
		inputs = append(inputs, M{"listen": "127.0.0.1", "port": 10808, "protocol": "socks", "settings": M{"auth": "noauth", "udp": true, "ip": "127.0.0.1"}})
	}
	if fd >= 0 {
		os.Setenv("xray.tun.fd", strconv.Itoa(fd))
		inputs = append(inputs, M{"protocol": "tun", "settings": M{"MTU": 1280}})
	}
	if len(inputs) > 0 {
		cfg["inbounds"] = inputs
	}
	b, err := json.Marshal(cfg)
	if err != nil {
		return nil, err
	}
	return core.StartInstance("json", b)
}

//export VPStart
func VPStart(link *C.char, fd C.int) C.int {
	mu.Lock()
	defer mu.Unlock()
	if live != nil || fd < 0 {
		return -1
	}
	s, e := start(C.GoString(link), int(fd))
	if e != nil {
		return -1
	}
	live = s
	return 0
}

//export VPStartProxy
func VPStartProxy(link *C.char) C.int {
	mu.Lock()
	defer mu.Unlock()
	if live != nil {
		return -1
	}
	instance, err := startWithProxy(C.GoString(link), -1, true)
	if err != nil {
		return -1
	}
	live = instance
	return 0
}

//export VPStop
func VPStop() {
	mu.Lock()
	defer mu.Unlock()
	if live != nil {
		live.Close()
		live = nil
	}
}

//export VPValid
func VPValid(link *C.char) C.int {
	_, e := outbound(C.GoString(link))
	if e != nil {
		return 0
	}
	return 1
}

//export VPPing
func VPPing(link *C.char) C.int {
	return C.int(ping(C.GoString(link)))
}

func ping(link string) int {
	return measure(link, defaultProbeTimeoutMS)[0]
}

// Only measurement instances share this context. Never cancel the live tunnel.
var probeLock sync.Mutex
var batchContext, cancelBatch = context.WithCancel(context.Background())

//export VPCancelProbes
func VPCancelProbes() {
	probeLock.Lock()
	previous := cancelBatch
	batchContext, cancelBatch = context.WithCancel(context.Background())
	probeLock.Unlock()
	previous()
}

//export VPMeasureGeo
func VPMeasureGeo(link *C.char, output *C.int, timeout C.int) {
	m := measure(C.GoString(link), int(timeout))
	dst := unsafe.Slice(output, 8)
	for i, n := range m {
		dst[i] = C.int(n)
	}
}

//export VPFirstPing
func VPFirstPing(link *C.char, timeout C.int) C.int {
	return C.int(measureMode(C.GoString(link), int(timeout), true)[0])
}

func measure(link string, timeout int) [8]int {
	return measureMode(link, timeout, false)
}

func measureMode(link string, timeout int, quick bool) [8]int {
	fail := [8]int{-1, -1, 100, -1, -1, -1}
	probeLock.Lock()
	parent := batchContext
	probeLock.Unlock()
	s, e := start(link, -1)
	if e != nil {
		return fail
	}
	defer s.Close()
	return probe(parent, s, quick, timeout, link)
}

//export VPLive
func VPLive() C.int {
	mu.Lock()
	current := live
	mu.Unlock()
	if current == nil {
		return -1
	}
	return C.int(probe(context.Background(), current, true, 9000, "")[0])
}

func probe(parent context.Context, s *core.Instance, quick bool, timeout int, link string) [8]int {
	budget := time.Duration(max(3000, min(timeout, 10000))) * time.Millisecond
	transport := &http.Transport{DisableKeepAlives: false, DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
		dest, e := xn.ParseDestination("tcp:" + addr)
		if e != nil {
			return nil, e
		}
		return core.Dial(ctx, s, dest)
	}}
	client := http.Client{Transport: transport, Timeout: budget, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	defer transport.CloseIdleConnections()
	ctx, cancel := context.WithTimeout(parent, 18*time.Second)
	defer cancel()
	request := func(ctx context.Context, url string, payload bool) observation {
		req, err := http.NewRequestWithContext(ctx, "GET", url, nil)
		if err != nil {
			return observation{}
		}
		req.Header.Set("Cache-Control", "no-cache, no-store")
		if payload {
			req.Header.Set("Accept-Encoding", "identity")
			if strings.HasSuffix(url, ".webp") {
				req.Header.Set("Range", "bytes=0-16383")
			}
		}
		var lock sync.Mutex
		var headers time.Time
		trace := &httptrace.ClientTrace{GotConn: func(httptrace.GotConnInfo) { lock.Lock(); headers = time.Now(); lock.Unlock() }}
		now := time.Now()
		resp, err := client.Do(req.WithContext(httptrace.WithClientTrace(ctx, trace)))
		if err != nil {
			return observation{}
		}
		defer resp.Body.Close()
		lock.Lock()
		start := headers
		lock.Unlock()
		elapsed := time.Since(start)
		if start.IsZero() || !validResponse(resp, url, payload) {
			return observation{}
		}
		return observation{elapsed.Nanoseconds(), time.Since(now)}
	}
	return runProbe(ctx, budget, quick, request, func(ctx context.Context) [2]int {
		return routeCountry(ctx, &client, link)
	})
}

func main() {}
