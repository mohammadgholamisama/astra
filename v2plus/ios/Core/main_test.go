package main

import (
	"context"
	"encoding/base64"
	xn "github.com/xtls/xray-core/common/net"
	"github.com/xtls/xray-core/core"
	"io"
	"net"
	"os"
	"strings"
	"syscall"
	"testing"
	"time"
)

func TestLinks(t *testing.T) {
	id := "00000000-0000-4000-8000-000000000001"
	key := base64.StdEncoding.EncodeToString([]byte(strings.Repeat("a", 32)))
	for _, l := range []string{"vless://" + id + "@example.org:443?security=tls&type=ws", "vmess://" + id + "@example.org:443", "trojan://fake@example.org:443", "ss://aes-128-gcm:sample@example.org:443", "wireguard://" + key + "@127.0.0.1:51820?address=10.0.0.2/32&publickey=" + key, "vless://" + id + "@example.org:443?security=reality&type=xhttp&pbk=" + strings.TrimRight(key, "=") + "&sid=abcd"} {
		s, e := start(l, -1)
		if e != nil {
			t.Error(strings.Split(l, ":")[0], e)
			continue
		}
		s.Close()
	}
}
func TestTunnel(t *testing.T) {
	pair, e := syscall.Socketpair(syscall.AF_UNIX, syscall.SOCK_DGRAM, 0)
	if e != nil {
		t.Fatal(e)
	}
	f := os.NewFile(uintptr(pair[0]), "test")
	defer f.Close()
	s, e := start("trojan://example@example.org:443", pair[1])
	if e != nil {
		t.Fatal(e)
	}
	f.Write([]byte{0, 0, 0, 2, 69, 0, 0, 20, 0, 0, 0, 0, 64, 1, 0, 0, 10, 0, 0, 2, 10, 0, 0, 1})
	time.Sleep(50 * time.Millisecond)
	syscall.Shutdown(pair[0], syscall.SHUT_RDWR)
	s.Close()
}
func TestTransfer(t *testing.T) {
	l, e := net.Listen("tcp", "127.0.0.1:0")
	if e != nil {
		t.Fatal(e)
	}
	defer l.Close()
	go func() {
		c, e := l.Accept()
		if e == nil {
			defer c.Close()
			io.Copy(c, c)
		}
	}()
	s, e := core.StartInstance("json", []byte(`{"outbounds":[{"protocol":"freedom"}]}`))
	if e != nil {
		t.Fatal(e)
	}
	defer s.Close()
	d, _ := xn.ParseDestination("tcp:" + l.Addr().String())
	c, e := core.Dial(context.Background(), s, d)
	if e != nil {
		t.Fatal(e)
	}
	defer c.Close()
	c.Write([]byte("hello"))
	buf := make([]byte, 5)
	if _, e = io.ReadFull(c, buf); e != nil || string(buf) != "hello" {
		t.Fatal(e)
	}
}

func TestLivePing(t *testing.T) {
	if os.Getenv("LIVE_PING") != "1" {
		t.Skip("Set LIVE_PING=1 to reach Google via a loopback VLESS server")
	}
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	port := strings.Split(listener.Addr().String(), ":")[1]
	listener.Close()
	id := "00000000-0000-4000-8000-000000000001"
	cfg := `{"inbounds":[{"listen":"127.0.0.1","port":` + port + `,"protocol":"vless","settings":{"clients":[{"id":"` + id + `"}],"decryption":"none"}}],"outbounds":[{"protocol":"freedom"}]}`
	server, err := core.StartInstance("json", []byte(cfg))
	if err != nil {
		t.Fatal(err)
	}
	defer server.Close()
	link := "vless://" + id + "@127.0.0.1:" + port + "?security=none&type=tcp"
	first := measureMode(link, 9000, true)
	if first[0] <= 0 || first[1] != -1 || first[3] != -1 {
		t.Fatal("initial ping did not return independently", first)
	}
	values := measure(link, 9000)
	ms := values[0]
	if values[4] < 1 || values[5] < ms || ms < 1 {
		t.Fatal("HTTPS 204 unavailable")
	}
	t.Log("HTTPS 204 via local VLESS", ms, "ms")
}

func TestAndroidSamples(t *testing.T) {
	m, j, l, w := evaluate([]int64{10000000, 12000000, 0, 50000000, 54000000}, 9000000)
	if m != 31 || j != 3 || l != 20 || w != 54 {
		t.Fatal(m, j, l, w)
	}
	m, j, l, w = evaluate([]int64{0, 0}, 9500000)
	if m != 10 || j != -1 || l != 67 || w != 10 {
		t.Fatal(m, j, l, w)
	}
}

// A candidate must never reuse the live instance, even when it rejects every dial.
func TestCandidateWithBlockedLiveInstance(t *testing.T) {
	if os.Getenv("LIVE_PING") != "1" {
		t.Skip("requires local VLESS and HTTPS")
	}
	blocked, err := core.StartInstance("json", []byte(`{"outbounds":[{"protocol":"blackhole"}]}`))
	if err != nil {
		t.Fatal(err)
	}
	defer blocked.Close()
	mu.Lock()
	previous := live
	live = blocked
	mu.Unlock()
	defer func() { mu.Lock(); live = previous; mu.Unlock() }()
	TestLivePing(t)
	if live != blocked {
		t.Fatal("candidate replaced live instance")
	}
}
