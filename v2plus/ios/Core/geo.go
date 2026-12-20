package main

import (
	"context"
	"encoding/binary"
	"io"
	"net"
	"net/http"
	"sort"
	"strings"
	"time"
)

func iranEntry(ips []net.IP) bool {
	if len(ips) == 0 {
		return false
	}
	for _, ip := range ips {
		v := ip.To4()
		if v == nil {
			return false
		}
		n := binary.BigEndian.Uint32(v)
		if sort.Search(len(iranBounds), func(i int) bool { return iranBounds[i] > n })%2 == 0 {
			return false
		}
	}
	return true
}
func entryHost(link string) string {
	out, err := outbound(link)
	if err != nil {
		return ""
	}
	settings, _ := out["settings"].(M)
	for _, key := range []string{"servers", "vnext", "peers"} {
		rows, _ := settings[key].([]M)
		if len(rows) == 0 {
			continue
		}
		if addr, ok := rows[0]["address"].(string); ok {
			return addr
		}
		ep, _ := rows[0]["endpoint"].(string)
		host, _, _ := net.SplitHostPort(ep)
		return host
	}
	return ""
}

// Negative second byte marks a confirmed Iranian entry with a foreign exit.
func countryBytes(body string, iran bool) [2]int {
	for _, line := range strings.Split(body, "\n") {
		code, ok := strings.CutPrefix(strings.TrimSpace(line), "loc=")
		if !ok || len(code) != 2 || code == "XX" || code == "IR" || code[0] < 'A' || code[0] > 'Z' || code[1] < 'A' || code[1] > 'Z' {
			continue
		}
		b := int(code[1])
		if iran {
			b = -b
		}
		return [2]int{int(code[0]), b}
	}
	return [2]int{}
}
func routeCountry(parent context.Context, client *http.Client, link string) [2]int {
	ctx, cancel := context.WithTimeout(parent, 1800*time.Millisecond)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, "GET", "https://cp.cloudflare.com/cdn-cgi/trace", nil)
	if err != nil {
		return [2]int{}
	}
	resp, err := client.Do(req)
	if err != nil {
		return [2]int{}
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return [2]int{}
	}
	b, err := io.ReadAll(io.LimitReader(resp.Body, 2048))
	if err != nil {
		return [2]int{}
	}
	ips, _ := net.DefaultResolver.LookupIP(ctx, "ip4", entryHost(link))
	return countryBytes(string(b), iranEntry(ips))
}
