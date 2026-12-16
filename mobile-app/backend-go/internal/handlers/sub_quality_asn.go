package handlers

import (
	"log"
	"net"
	"net/netip"
	"os"
	"strings"

	"github.com/oschwald/maxminddb-golang"
)

type qualityASNLookup interface {
	Lookup(net.IP, any) error
}

type qualityASNRecord struct {
	Number       uint32 `maxminddb:"autonomous_system_number"`
	Organization string `maxminddb:"autonomous_system_organization"`
}

type qualityNetwork struct {
	index        byte
	source       string
	number       uint32
	organization string
}

var qualityASNAliases = map[uint32]byte{
	197207: 1, 43358: 1, // MCI
	44244: 2,           // Irancell
	57218: 3, 62140: 3, // Rightel
	31549: 4, 34369: 4, // Shatel
	58224: 5, 51119: 5, 51828: 5, 59587: 5, 58085: 5, 59628: 5, // TCI
}

func openQualityASN() qualityASNLookup {
	path := os.Getenv("ASTRA_QUALITY_ASN_DB")
	if path == "" {
		path = "asn.mmdb"
	}
	db, err := maxminddb.Open(path)
	if err != nil {
		log.Printf("subscription quality: ASN lookup unavailable: %v", err)
		return nil
	}
	return db
}

func resolveQualityNetwork(db qualityASNLookup, ip string, viaVPN bool) qualityNetwork {
	unknown := qualityNetwork{source: "unknown"}
	if db == nil || viaVPN {
		return unknown
	}
	addr, err := netip.ParseAddr(strings.TrimSpace(ip))
	if err != nil {
		return unknown
	}
	addr = addr.Unmap()
	if !addr.IsGlobalUnicast() || addr.IsPrivate() {
		return unknown
	}
	var record qualityASNRecord
	if err := db.Lookup(addr.AsSlice(), &record); err != nil || record.Number == 0 {
		return unknown
	}
	return qualityNetwork{
		index: qualityASNAliases[record.Number], source: "asn",
		number: record.Number, organization: strings.TrimSpace(record.Organization),
	}
}
