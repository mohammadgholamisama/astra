package main

import (
	"net"
	"testing"
)

func TestGeo(t *testing.T) {
	if !iranEntry([]net.IP{net.ParseIP("2.144.0.1")}) || iranEntry([]net.IP{net.ParseIP("2.144.0.1"), net.ParseIP("1.1.1.1")}) {
		t.Fatal("entry")
	}
	if countryBytes("loc=DE\n", true) != [2]int{68, -69} || countryBytes("loc=IR", true) != [2]int{} || countryBytes("loc=DE", false) != [2]int{68, 69} {
		t.Fatal("exit")
	}
	if entryHost("vless://00000000-0000-4000-8000-000000000001@example.org:443?security=none&type=tcp") != "example.org" {
		t.Fatal("host")
	}
}
