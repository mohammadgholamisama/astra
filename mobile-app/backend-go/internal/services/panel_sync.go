package services

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"

	"github.com/mohammadgholamisama/v2ray-ping-hub/internal/config"
	"github.com/mohammadgholamisama/v2ray-ping-hub/internal/models"
)

// PanelSyncService pushes fingerprint rankings to Astra config-order.
type PanelSyncService struct {
	enabled bool
	baseURL string
	apiKey  string
	client  *http.Client
}

func NewPanelSyncService(cfg *config.Config) *PanelSyncService {
	return &PanelSyncService{
		enabled: cfg.PanelSyncEnabled,
		baseURL: strings.TrimRight(cfg.PanelBaseURL, "/"),
		apiKey:  cfg.PanelAPIKey,
		client: &http.Client{
			Timeout: cfg.PanelTimeout,
		},
	}
}

// SyncPingRanks pushes successful fingerprint ranks to Astra config-order.
// Quality order (packet → speed → ping) is applied before POST; failures omitted.
func (s *PanelSyncService) SyncPingRanks(ctx context.Context, ranks []models.FingerprintRank) error {
	if !s.enabled {
		return nil
	}
	if strings.TrimSpace(s.baseURL) == "" {
		return fmt.Errorf("panel base url is empty")
	}
	if strings.TrimSpace(s.apiKey) == "" {
		return fmt.Errorf("PANEL_API_KEY is empty — set it to your Astra X-Api-Key")
	}
	if len(ranks) == 0 {
		return fmt.Errorf("no fingerprint ranks to sync")
	}

	best := map[string]models.FingerprintRank{}
	for _, r := range ranks {
		host := strings.TrimSpace(strings.ToLower(r.Host))
		if host == "" || r.Port < 1 || r.Port > 65535 {
			continue
		}
		match := strings.TrimSpace(strings.ToLower(r.MatchHost))
		key := fmt.Sprintf("%s|%d|%s", host, r.Port, match)
		label := strings.TrimSpace(r.Label)
		if len(label) > 128 {
			label = label[:128]
		}
		devN := r.DeviceCount
		if r.AvgPing > 0 && devN < 1 {
			devN = 1
		}
		sampleN := r.SampleCount
		if sampleN < 1 {
			sampleN = 1
		}
		cand := models.FingerprintRank{
			Host:            host,
			Port:            r.Port,
			MatchHost:       match,
			Label:           label,
			AvgPing:         r.AvgPing,
			DownloadKbps:    r.DownloadKbps,
			UploadKbps:      r.UploadKbps,
			PacketLossPct:   r.PacketLossPct,
			HasPacketLoss:   r.HasPacketLoss,
			JitterMs:        r.JitterMs,
			StabilityPct:    r.StabilityPct,
			UptimePct:       r.UptimePct,
			SampleCount:     sampleN,
			DeviceCount:     devN,
			FailDeviceCount: r.FailDeviceCount,
			OperatorPings:   append([]models.OperatorPing(nil), r.OperatorPings...),
		}
		candPacketOK := cand.HasPacketLoss && cand.PacketLossPct >= 0 && cand.PacketLossPct < 100
		candOK := cand.AvgPing > 0 || cand.DownloadKbps > 0 || cand.UploadKbps > 0 || candPacketOK || cand.StabilityPct > 0 || cand.UptimePct > 0
		if !candOK {
			continue
		}
		prev, ok := best[key]
		if !ok {
			best[key] = cand
			continue
		}
		merged := prev
		// Weighted average ping by device_count (not min) so multi-device
		// / multi-operator rows match the ranking Astra applies on sub.
		if cand.AvgPing > 0 && prev.AvgPing > 0 {
			w0 := prev.DeviceCount
			if w0 < 1 {
				w0 = 1
			}
			w1 := cand.DeviceCount
			if w1 < 1 {
				w1 = 1
			}
			merged.AvgPing = (prev.AvgPing*float64(w0) + cand.AvgPing*float64(w1)) / float64(w0+w1)
		} else if cand.AvgPing > 0 && prev.AvgPing <= 0 {
			merged.AvgPing = cand.AvgPing
		}
		if cand.DownloadKbps > merged.DownloadKbps {
			merged.DownloadKbps = cand.DownloadKbps
		}
		if cand.UploadKbps > merged.UploadKbps {
			merged.UploadKbps = cand.UploadKbps
		}
		if cand.HasPacketLoss {
			if !merged.HasPacketLoss || cand.PacketLossPct < merged.PacketLossPct {
				merged.HasPacketLoss = true
				merged.PacketLossPct = cand.PacketLossPct
			}
		}
		if cand.JitterMs >= 0 && (merged.JitterMs < 0 || cand.JitterMs < merged.JitterMs) {
			merged.JitterMs = cand.JitterMs
		}
		if cand.StabilityPct > merged.StabilityPct {
			merged.StabilityPct = cand.StabilityPct
		}
		if cand.UptimePct > merged.UptimePct {
			merged.UptimePct = cand.UptimePct
		}
		if cand.DeviceCount > merged.DeviceCount {
			merged.DeviceCount = cand.DeviceCount
		}
		if cand.SampleCount > merged.SampleCount {
			merged.SampleCount = cand.SampleCount
		}
		if cand.Label != "" && merged.Label == "" {
			merged.Label = cand.Label
		}
		merged.OperatorPings = mergeOperatorPings(merged.OperatorPings, cand.OperatorPings)
		best[key] = merged
	}
	if len(best) == 0 {
		return fmt.Errorf("no fingerprint ranks to sync")
	}

	items := make([]models.FingerprintRank, 0, len(best))
	for _, r := range best {
		items = append(items, r)
	}
	items = arrangeFingerprintSlots(items)

	body := models.PingRankBody{Items: items}
	payload, err := json.Marshal(body)
	if err != nil {
		return fmt.Errorf("marshal: %w", err)
	}

	url := s.baseURL + "/api/admin/config-order/ping-rank"
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, url, bytes.NewReader(payload))
	if err != nil {
		return fmt.Errorf("build request: %w", err)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json")
	req.Header.Set("X-Api-Key", s.apiKey)

	start := time.Now()
	resp, err := s.client.Do(req)
	if err != nil {
		return fmt.Errorf("panel request failed: %w", err)
	}
	defer resp.Body.Close()

	respBody, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return fmt.Errorf("panel sync HTTP %d in %s: %s",
			resp.StatusCode, time.Since(start).Round(time.Millisecond), truncate(string(respBody), 400))
	}
	_ = start
	return nil
}

// SyncSortedConfigs is kept for manual sync — converts ranked configs to fingerprints.
func (s *PanelSyncService) SyncSortedConfigs(ctx context.Context, configs []models.RankedConfig) error {
	ranks := make([]models.FingerprintRank, 0, len(configs))
	for _, c := range configs {
		ranks = append(ranks, models.FingerprintRank{
			Host:          c.Host,
			Port:          c.Port,
			MatchHost:     c.MatchHost,
			Label:         c.Remark,
			AvgPing:       c.AvgPing,
			DeviceCount:   c.DeviceCount,
			OperatorPings: append([]models.OperatorPing(nil), c.OperatorPings...),
		})
	}
	return s.SyncPingRanks(ctx, ranks)
}

func mergeOperatorPings(a, b []models.OperatorPing) []models.OperatorPing {
	if len(a) == 0 && len(b) == 0 {
		return nil
	}
	byOp := map[models.Operator]models.OperatorPing{}
	for _, p := range a {
		byOp[p.Operator] = p
	}
	for _, p := range b {
		prev, ok := byOp[p.Operator]
		if !ok {
			byOp[p.Operator] = p
			continue
		}
		// Prefer a positive sample; if both positive keep the lower ping.
		if p.HasSample && p.PingMs > 0 {
			if !prev.HasSample || prev.PingMs <= 0 || p.PingMs < prev.PingMs {
				byOp[p.Operator] = p
				continue
			}
		}
		if p.UpdatedAt > prev.UpdatedAt {
			out := prev
			out.UpdatedAt = p.UpdatedAt
			byOp[p.Operator] = out
		}
	}
	out := make([]models.OperatorPing, 0, len(models.AllOperators))
	for _, op := range models.AllOperators {
		if p, ok := byOp[op]; ok {
			out = append(out, p)
		}
	}
	for op, p := range byOp {
		known := false
		for _, k := range models.AllOperators {
			if k == op {
				known = true
				break
			}
		}
		if !known {
			out = append(out, p)
		}
	}
	return out
}

func truncate(s string, n int) string {
	s = strings.TrimSpace(s)
	if len(s) <= n {
		return s
	}
	return s[:n] + "…"
}
