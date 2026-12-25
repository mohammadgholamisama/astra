"""Integration with checkout of Astra's Go hub. Uses ephemeral local Redis, no production requests."""
from pathlib import Path
import tempfile, time, subprocess, os, json, hmac, base64, hashlib
root = Path(__file__).resolve().parents[1]
hub = root.parents[1] / 'mobile-app/backend-go'
with tempfile.TemporaryDirectory(dir='/tmp') as td:
    tmp = Path(td)
    socket = tmp/'redis.sock'
    redis = subprocess.Popen(['redis-server','--port','0','--unixsocket',str(socket),'--save','','--appendonly','no'], cwd=tmp, stdout=subprocess.DEVNULL)
    try:
        scope='a'*32
        payload=scope+'.'+str(int(time.time())+600)
        def mac(value):
            return hmac.new(b'local-test',value.encode(),hashlib.sha256).hexdigest()
        token=payload+'.'+mac('v2plus-grant:'+payload)
        proof='YWJj.'+mac('v2plus-endpoint:'+scope+':abc')[:32]
        (tmp/'main.swift').write_text('''import Foundation
let grant = Grant(endpoint: URL(string:"https://test.example/api/v1/sub-quality")!, token:"TOKEN")
let route = Route(id: UUID(),link:"trojan://fake@example.org:443",proof:"PROOF")
let feed = Feed(id:UUID(),source:"https://sub.vokqem.ir/sub/example",routes:[route],grant:grant)
let original = Quality.reports(for:[feed], selected:[route.id], metrics:[route.id:Metric(ms:80,jitter:5,loss:0,transfer:40)],device:String(repeating:"d",count:32))[0][0]
let network = UUID()
let encoded = try JSONEncoder().encode(ProviderReport(original, network:network)!)
let decoded = try JSONDecoder().decode(ProviderReport.self, from:encoded)
precondition(decoded.network == network)
let req = decoded.request!
try req.httpBody!.write(to:URL(fileURLWithPath:"body"))
try req.value(forHTTPHeaderField:"Authorization")!.write(toFile:"auth",atomically:true,encoding:.utf8)
'''.replace('TOKEN',token).replace('PROOF',proof))
        # No probe is executed during this isolated serialization check.
        (tmp/'stub.c').write_text('int VPFirstPing(const char *s,int timeout){return -1;} void VPMeasureGeo(const char *s,int *out,int timeout){} int VPValid(const char*s){return 0;}')
        subprocess.run(['clang','-c','stub.c'],cwd=tmp,check=True)
        subprocess.run(['swiftc',root/'Shared/Feed.swift',root/'Shared/Quality.swift',root/'Shared/RouteProbe.swift','main.swift','-import-objc-header',root/'Shared/Bridge.h','stub.o','-o','sender'],cwd=tmp,check=True)
        subprocess.run(['./sender'],cwd=tmp,check=True)
        (tmp/'ios_test.go').write_text('''package handlers
import("testing";"os";"net/http/httptest";"bytes";"github.com/gofiber/fiber/v2";"github.com/redis/go-redis/v9";"context";"encoding/json";"net")
func TestIOSReport(t *testing.T){
 dir:=os.Getenv("TESTDIR")
 r:=redis.NewClient(&redis.Options{Network:"unix",Addr:dir+"/redis.sock"});defer r.Close()
 a:=fiber.New()
 a.Use(func(c *fiber.Ctx) error { c.Context().SetRemoteAddr(&net.TCPAddr{IP:net.IPv4(127,0,0,1)});return c.Next() })
 RegisterSubQuality(a,r,"local-test")
 b,_:=os.ReadFile(dir+"/body");h,_:=os.ReadFile(dir+"/auth")
 req:=httptest.NewRequest("POST","/api/v1/sub-quality",bytes.NewReader(b))
 req.Header.Set("Authorization",string(h));req.Header.Set("Content-Type","application/json")
 req.Header.Set("X-Real-IP","5.120.0.1")
 resp,e:=a.Test(req);if e!=nil{t.Fatal(e)};defer resp.Body.Close()
 if resp.StatusCode!=204||r.DBSize(context.Background()).Val()==0{t.Fatal(resp.StatusCode)}
 events:=r.ZRange(context.Background(),subQualityKey+":recent",0,-1).Val()
 if len(events)!=1{t.Fatal("missing or duplicate report")}
 var event []any
 if err:=json.Unmarshal([]byte(events[0]),&event);err!=nil{t.Fatal(err)}
 if event[3]!=float64(1)||event[4]!=float64(1)||event[5]!=float64(80)||event[6]!=float64(5)||event[7]!=float64(0){t.Fatal("incorrect measurement")}
 if os.Getenv("ASTRA_QUALITY_ASN_DB")!="" {
  if event[2]!="irancell"||event[12]!="asn"||event[13]==float64(0){t.Fatalf("incorrect operator: %v %v %v",event[2],event[12],event[13])}
  t.Log("physical source classified as Irancell by ASN")
 }
 t.Log("Swift provider request accepted, HTTP 204, correct measurement recorded in Redis")
}''')
        (tmp/'overlay.json').write_text(json.dumps({'Replace':{str(hub/'internal/handlers/ios_test.go'):str(tmp/'ios_test.go')}}))
        subprocess.run(['go','test','-overlay',tmp/'overlay.json','-run','^TestIOSReport$','-count=1','-v','./internal/handlers'],cwd=hub,env=dict(os.environ,TESTDIR=td),check=True)
        if os.environ.get("ASTRA_TEST_PANEL") == "1":
            if not os.environ.get("ASTRA_QUALITY_ASN_DB"):
                raise RuntimeError("Panel assertion requires an ASN database")
            # Exercise the actual admin endpoint with the hub's Redis receipt.
            # Only the admin dependency is overridden, and all data is temporary.
            import sys
            panel_check = """
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.api.config_orders import router, get_current_admin
app = FastAPI()
app.include_router(router)
app.dependency_overrides[get_current_admin] = lambda: None
with TestClient(app) as client:
    response = client.get("/api/admin/config-order/quality")
    assert response.status_code == 200, response.status_code
    data = response.json()
    assert data["samples"] == data["responsive"] == data["device_count"] == data["run_count"] == 1
    row = data["devices"][0]
    detail = row["network_details"][0]
    assert detail["name"] == "ایرانسل" and detail["source"] == "asn"
    assert detail["samples"] == detail["responsive"] == 1
    assert row["latest_run"]["measured"] == row["latest_run"]["samples"] == 1
    print("Astra admin API: Irancell, ASN source, 1/1 sample, 1 measured run")
"""
            subprocess.run([sys.executable, "-c", panel_check], cwd=tmp, check=True,
                env=dict(os.environ, PYTHONPATH=str(root.parents[1] / "backend"),
                         ASTRA_REDIS_URL=f"unix://{socket}", DATABASE_URL=f"sqlite+aiosqlite:///{tmp / 'panel.db'}"))

    finally:
        redis.terminate()
        redis.wait()
