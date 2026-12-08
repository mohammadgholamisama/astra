package services

import (
	"fmt"
	"regexp"
	"sort"
	"strings"

	"github.com/mohammadgholamisama/v2ray-ping-hub/internal/models"
)

// Keep in sync with Astra backend ping_category_order.py
const (
	directSlot = 60
	tunnelSlot = 18
	gamingSlot = 2
)

var (
	reGaming = regexp.MustCompile(`(?i)گیمینگ|gaming|\bgame\b|گیم\b`)
	reTunnel = regexp.MustCompile(`(?i)تانل|تونل|tunnel`)
	reDirect = regexp.MustCompile(`(?i)مستقیم|mostaghim|direct`)
)

func detectCategory(label string) string {
	t := strings.ToLower(label)
	if reGaming.MatchString(t) {
		return "gaming"
	}
	if reTunnel.MatchString(t) {
		return "tunnel"
	}
	if reDirect.MatchString(t) {
		return "direct"
	}
	return "other"
}

func lossSortKey(it models.FingerprintRank) float64 {
	if !it.HasPacketLoss {
		return 101
	}
	if it.PacketLossPct < 0 {
		return 101
	}
	return it.PacketLossPct
}

func jitterSortKey(it models.FingerprintRank) float64 {
	if it.JitterMs < 0 {
		return 1e18
	}
	return it.JitterMs
}

func stabilitySortKey(it models.FingerprintRank) float64 {
	if it.StabilityPct < 0 {
		return -1
	}
	return it.StabilityPct
}

// New / missing uptime → 100 (no penalty). Higher is better.
func uptimeSortKey(it models.FingerprintRank) float64 {
	if it.UptimePct < 0 {
		return 100
	}
	return it.UptimePct
}

// arrangeFingerprintSlots: 60 مستقیم → 18 تانل → 2 گیمینگ → rest by quality.
// Success = positive ping OR speed OR packet loss < 100% OR stability > 0.
// Quality: stability ↓ → uptime ↓ → jitter ↑ → ping ↑ → upload ↓ → download ↓ → loss ↑
func arrangeFingerprintSlots(items []models.FingerprintRank) []models.FingerprintRank {
	ok := make([]models.FingerprintRank, 0, len(items))
	rest := make([]models.FingerprintRank, 0)
	for _, it := range items {
		packetOk := it.HasPacketLoss && it.PacketLossPct >= 0 && it.PacketLossPct < 100
		stabOk := it.StabilityPct > 0
		upOk := it.UptimePct > 0
		if it.AvgPing > 0 || it.DownloadKbps > 0 || it.UploadKbps > 0 || packetOk || stabOk || upOk {
			ok = append(ok, it)
		} else {
			rest = append(rest, it)
		}
	}

	pingKey := func(p float64) float64 {
		if p > 0 {
			return p
		}
		return 1e18
	}

	quality := func(a, b models.FingerprintRank) bool {
		sa, sb := stabilitySortKey(a), stabilitySortKey(b)
		if sa != sb {
			return sa > sb
		}
		ua, ub := uptimeSortKey(a), uptimeSortKey(b)
		if ua != ub {
			return ua > ub
		}
		ja, jb := jitterSortKey(a), jitterSortKey(b)
		if ja != jb {
			return ja < jb
		}
		pa, pb := pingKey(a.AvgPing), pingKey(b.AvgPing)
		if pa != pb {
			return pa < pb
		}
		if a.UploadKbps != b.UploadKbps {
			return a.UploadKbps > b.UploadKbps
		}
		if a.DownloadKbps != b.DownloadKbps {
			return a.DownloadKbps > b.DownloadKbps
		}
		la, lb := lossSortKey(a), lossSortKey(b)
		if la != lb {
			return la < lb
		}
		da, db := a.DeviceCount, b.DeviceCount
		if da < 1 {
			da = 1
		}
		if db < 1 {
			db = 1
		}
		if da != db {
			return da > db
		}
		if a.Host != b.Host {
			return a.Host < b.Host
		}
		return a.Port < b.Port
	}

	buckets := map[string][]models.FingerprintRank{
		"direct": {},
		"tunnel": {},
		"gaming": {},
		"other":  {},
	}
	for _, it := range ok {
		cat := detectCategory(it.Label)
		buckets[cat] = append(buckets[cat], it)
	}
	for cat := range buckets {
		sort.SliceStable(buckets[cat], func(i, j int) bool {
			return quality(buckets[cat][i], buckets[cat][j])
		})
	}

	picked := map[string]struct{}{}
	keyOf := func(r models.FingerprintRank) string {
		return fmt.Sprintf("%s|%d|%s", strings.ToLower(r.Host), r.Port, strings.ToLower(r.MatchHost))
	}
	slotOf := map[string]int{
		"direct": directSlot,
		"tunnel": tunnelSlot,
		"gaming": gamingSlot,
	}
	head := make([]models.FingerprintRank, 0, directSlot+tunnelSlot+gamingSlot)
	for _, cat := range []string{"direct", "tunnel", "gaming"} {
		list := buckets[cat]
		n := slotOf[cat]
		if len(list) < n {
			n = len(list)
		}
		for i := 0; i < n; i++ {
			head = append(head, list[i])
			picked[keyOf(list[i])] = struct{}{}
		}
	}

	leftover := make([]models.FingerprintRank, 0)
	for _, it := range ok {
		if _, seen := picked[keyOf(it)]; !seen {
			leftover = append(leftover, it)
		}
	}
	sort.SliceStable(leftover, func(i, j int) bool {
		return quality(leftover[i], leftover[j])
	})
	sort.SliceStable(rest, func(i, j int) bool {
		if rest[i].Host != rest[j].Host {
			return rest[i].Host < rest[j].Host
		}
		return rest[i].Port < rest[j].Port
	})

	out := make([]models.FingerprintRank, 0, len(items))
	out = append(out, head...)
	out = append(out, leftover...)
	out = append(out, rest...)
	return out
}
