package main

import (
	"github.com/xtls/xray-core/core"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"testing"
	"time"
)

func TestProxyModes(t *testing.T) {
	dest := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(204) }))
	defer dest.Close()
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	_, port, _ := net.SplitHostPort(l.Addr().String())
	l.Close()
	id := "00000000-0000-4000-8000-000000000001"
	server, err := core.StartInstance("json", []byte(`{"inbounds":[{"listen":"127.0.0.1","port":`+port+`,"protocol":"vless","settings":{"clients":[{"id":"`+id+`"}],"decryption":"none"}}],"outbounds":[{"protocol":"freedom"}]}`))
	if err != nil {
		t.Fatal(err)
	}
	defer server.Close()
	link := "vless://" + id + "@127.0.0.1:" + port + "?security=none&type=tcp"
	proxy, err := startWithProxy(link, -1, true)
	if err != nil {
		t.Fatal(err)
	}
	defer proxy.Close()
	candidate, err := start(link, -1)
	if err != nil {
		t.Fatal(err)
	}
	defer candidate.Close()
	for _, scheme := range []string{"socks5", "http"} {
		address, _ := url.Parse(scheme + "://127.0.0.1:10808")
		client := http.Client{Timeout: 4 * time.Second, Transport: &http.Transport{Proxy: http.ProxyURL(address), DisableKeepAlives: true}}
		resp, err := client.Get(dest.URL)
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		if resp.StatusCode != 204 {
			t.Fatal(scheme, resp.StatusCode)
		}
		t.Log(scheme, resp.StatusCode)
	}
}
