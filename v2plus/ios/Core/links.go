package main

import (
	"encoding/base64"
	"encoding/json"
	"errors"
	"net"
	"net/url"
	"strconv"
	"strings"
)

type M = map[string]any

var invalid = errors.New("invalid or unsupported configuration")

func decode(s string) string {
	b, _ := base64.RawStdEncoding.DecodeString(strings.NewReplacer("-", "+", "_", "/").Replace(strings.TrimRight(s, "=")))
	return string(b)
}
func outbound(line string) (M, error) {
	raw, _, _ := strings.Cut(strings.TrimSpace(line), "#")
	scheme, body, ok := strings.Cut(raw, "://")
	if !ok {
		return nil, invalid
	}
	if scheme == "vmess" && !strings.Contains(body, "@") {
		var v M
		if json.Unmarshal([]byte(decode(body)), &v) != nil {
			return nil, invalid
		}
		str := func(k string) string { a, _ := v[k].(string); return a }
		port := str("port")
		if n, ok := v["port"].(float64); ok {
			port = strconv.Itoa(int(n))
		}
		q := url.Values{}
		for k, key := range map[string]string{"net": "type", "host": "host", "path": "path", "sni": "sni", "tls": "security", "scy": "scy", "fp": "fp", "alpn": "alpn"} {
			q.Set(key, str(k))
		}
		raw = "vmess://" + url.User(str("id")).String() + "@" + net.JoinHostPort(str("add"), port) + "?" + q.Encode()
	}
	if scheme == "ss" && !strings.Contains(body, "@") {
		raw = "ss://" + decode(body)
	}
	if scheme == "wireguard" || scheme == "wg" || scheme == "ss" {
		if user, rest, found := strings.Cut(strings.TrimPrefix(raw, scheme+"://"), "@"); found {
			plain, e := url.PathUnescape(user)
			if e != nil {
				return nil, invalid
			}
			raw = scheme + "://" + url.User(plain).String() + "@" + rest
		}
	}
	u, e := url.Parse(raw)
	if e != nil || u.User == nil || u.Hostname() == "" {
		return nil, invalid
	}
	port, e := strconv.Atoi(u.Port())
	if e != nil || port < 1 || port > 65535 {
		return nil, invalid
	}
	cred := u.User.Username()
	if cred == "" {
		return nil, invalid
	}
	q, e := url.ParseQuery(strings.ReplaceAll(u.RawQuery, "+", "%2B"))
	if e != nil {
		return nil, invalid
	}
	get := q.Get
	node := M{"address": u.Hostname(), "port": port}
	out := M{"protocol": scheme}
	switch scheme {
	case "wg", "wireguard":
		key := func(k string) bool { return len(decode(k)) == 32 }
		if !key(cred) || !key(get("publickey")) || get("address") == "" {
			return nil, invalid
		}
		peer := M{"publicKey": get("publickey"), "endpoint": u.Host, "keepAlive": 25}
		if p := get("presharedkey"); p != "" {
			if !key(p) {
				return nil, invalid
			}
			peer["preSharedKey"] = p
		}
		if a := get("allowedips"); a != "" {
			peer["allowedIPs"] = strings.Split(a, ",")
		}
		settings := M{"noKernelTun": true, "secretKey": cred, "workers": 2, "address": strings.Split(get("address"), ","), "peers": []M{peer}}
		if mtu, _ := strconv.Atoi(get("mtu")); mtu >= 576 && mtu <= 9000 {
			settings["mtu"] = mtu
		}
		return M{"protocol": "wireguard", "settings": settings}, nil
	case "ss":
		if get("plugin") != "" {
			return nil, invalid
		}
		if !strings.Contains(cred, ":") {
			cred = decode(cred)
		}
		method, pw, ok := strings.Cut(cred, ":")
		if !ok || pw == "" {
			return nil, invalid
		}
		node["method"] = method
		node["password"] = pw
		out["protocol"] = "shadowsocks"
		out["settings"] = M{"servers": []M{node}}
	case "trojan":
		node["password"] = cred
		out["settings"] = M{"servers": []M{node}}
	case "vless", "vmess":
		user := M{"id": cred}
		if scheme == "vless" {
			enc := get("encryption")
			if enc == "" {
				enc = "none"
			}
			user["encryption"] = enc
			user["flow"] = get("flow")
		} else {
			user["security"] = get("scy")
		}
		node["users"] = []M{user}
		out["settings"] = M{"vnext": []M{node}}
	default:
		return nil, invalid
	}
	network := get("type")
	sec := get("security")
	if scheme == "trojan" && sec == "" {
		sec = "tls"
	}
	stream := M{"security": sec}
	switch network {
	case "", "tcp", "raw":
		network = "tcp"
	case "ws", "httpupgrade":
		stream[network+"Settings"] = M{"host": get("host"), "path": get("path")}
	case "grpc":
		service := get("serviceName")
		if service == "" {
			service = get("path")
		}
		stream["grpcSettings"] = M{"serviceName": service, "authority": get("authority")}
	case "splithttp", "xhttp":
		network = "xhttp"
		settings := M{"host": get("host"), "path": get("path"), "mode": get("mode")}
		if extra := get("extra"); extra != "" {
			var obj M
			if json.Unmarshal([]byte(extra), &obj) != nil {
				return nil, invalid
			}
			settings["extra"] = obj
		}
		stream["xhttpSettings"] = settings
	default:
		return nil, invalid
	}
	stream["network"] = network
	if sec == "tls" || sec == "reality" {
		sni := get("sni")
		if sni == "" {
			sni = get("host")
		}
		if sni == "" {
			sni = u.Hostname()
		}
		fp := get("fp")
		if fp == "" {
			fp = "chrome"
		}
		tls := M{"serverName": sni, "fingerprint": fp}
		if sec == "reality" {
			tls["publicKey"] = get("pbk")
			tls["shortId"] = get("sid")
			tls["spiderX"] = get("spx")
		} else if get("alpn") != "" {
			tls["alpn"] = strings.Split(get("alpn"), ",")
		}
		stream[sec+"Settings"] = tls
	} else if sec != "" && sec != "none" {
		return nil, invalid
	}
	out["streamSettings"] = stream
	return out, nil
}
