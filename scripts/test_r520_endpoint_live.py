#!/usr/bin/env python3
"""Isolated real-core regression: two failed WAN tags atomically replace;
same-domain healthy peer's open TCP flow remains intact; failed candidate
and healthy endpoint retain original address. Only TEST-NET/loopback is used.
Run on an isolated Linux CI runner with CAP_NET_ADMIN.
"""
import contextlib
import http.server
import json
import os
import pathlib
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

binary = str(pathlib.Path(sys.argv[1]).resolve())
rpc = str(pathlib.Path(sys.argv[2]).resolve())
root = pathlib.Path(tempfile.mkdtemp(prefix="wrb-r520-live-"))
old, new, missing = "192.0.2.10", "192.0.2.11", "192.0.2.13"
host = "wrb.test.invalid"
token = os.urandom(32).hex()
uid = "11111111-1111-4111-8111-111111111111"
processes = []
logs = []

def wait_for(fn, timeout=30):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            value = fn()
            if value:
                return value
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(0.2)
    try:
        print("last metrics:", json.dumps(metrics(),ensure_ascii=False),flush=True)
    except Exception as e:
        print("metrics unavailable:",str(e),flush=True)
    raise AssertionError("timed out waiting for real core state")

def core(name, config):
    path = root / (name+".json")
    path.write_text(json.dumps(config))
    fp = open(root/(name+".log"), "w+")
    logs.append(fp)
    env = dict(os.environ, SSL_CERT_FILE=str(root/"cert.pem"))
    p = subprocess.Popen([binary,"run","-c",str(path)],stdout=fp,stderr=subprocess.STDOUT,env=env)
    processes.append(p)
    return p

def stop(p):
    if p.poll() is None:
        p.terminate()
        try: p.wait(5)
        except subprocess.TimeoutExpired: p.kill(); p.wait()

def server(name,ip,port):
    return core(name,{"log":{"loglevel":"info"},"inbounds":[{"listen":ip,"port":port,"protocol":"vless","settings":{"clients":[{"id":uid}],"decryption":"none"},"streamSettings":{"network":"tcp","security":"tls","tlsSettings":{"certificates":[{"certificateFile":str(root/"cert.pem"),"keyFile":str(root/"key.pem")}]}}}],"outbounds":[{"protocol":"freedom","settings":{"finalRules":[{"action":"allow","network":"tcp","ip":["127.0.0.1/32"],"port":"24445,24447"}]}}]})

def rpc_call(method,tags,expected=None,new_ip=None,success=True):
    req={"token":token,"tags":tags}
    if expected: req["expected_address"]=expected
    if new_ip: req["new_ip"]=new_ip
    p=subprocess.run([rpc,method],input=json.dumps(req),text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=25)
    if success:
        assert p.returncode==0, p.stderr
        return json.loads(p.stdout)
    assert p.returncode!=0, "unexpected commit"
    return p.stderr.strip()

def metrics():
    with urllib.request.urlopen("http://127.0.0.1:19488/debug/vars",timeout=1) as r:
        return json.load(r)["observatory"] or {}

def socks(port,target_port):
    s=socket.create_connection(("127.0.0.1",port),timeout=3)
    s.sendall(b"\x05\x01\x00")
    assert s.recv(2)==b"\x05\x00"
    s.sendall(b"\x05\x01\x00\x01\x7f\x00\x00\x01"+target_port.to_bytes(2,"big"))
    def read(n):
        b=b""
        while len(b)<n:
            chunk=s.recv(n-len(b))
            if not chunk: raise OSError("SOCKS EOF")
            b+=chunk
        return b
    h=read(4); assert h[:2]==b"\x05\x00",h
    if h[3]==1: read(4)
    elif h[3]==4: read(16)
    elif h[3]==3: read(read(1)[0])
    else: raise AssertionError("invalid SOCKS address")
    read(2)
    return s

class Health(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(204);self.end_headers()
    def log_message(self,*args): pass
class Echo(socketserver.BaseRequestHandler):
    def handle(self):
        while True:
            b=self.request.recv(4096)
            if not b:return
            self.request.sendall(b)
class EchoServer(socketserver.ThreadingTCPServer):
    daemon_threads=True
    allow_reuse_address=True

try:
    for ip in [old,new,missing]:
        subprocess.run(["ip","addr","add",ip+"/32","dev","lo"],check=True)
    subprocess.run(["openssl","req","-x509","-newkey","rsa:2048","-nodes","-days","1","-subj","/CN="+host,"-addext","subjectAltName=DNS:"+host+",IP:127.0.0.1","-addext","basicConstraints=critical,CA:TRUE","-keyout",str(root/"key.pem"),"-out",str(root/"cert.pem")],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    https=http.server.ThreadingHTTPServer(("127.0.0.1",24445),Health)
    tls=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(root/"cert.pem",root/"key.pem")
    https.socket=tls.wrap_socket(https.socket,server_side=True)
    threading.Thread(target=https.serve_forever,daemon=True).start()
    echo=EchoServer(("127.0.0.1",24447),Echo)
    threading.Thread(target=echo.serve_forever,daemon=True).start()
    original=server("old",old,24443)
    peer=server("peer",old,24444)
    candidate=server("candidate",new,24443)
    tags=["__wrb_p_a","__wrb_p_b","__wrb_p_peer","__wrb_p_bad"]
    def outbound(tag,port):
        return {"tag":tag,"protocol":"vless","settings":{"vnext":[{"address":host,"port":port,"users":[{"id":uid,"encryption":"none"}]}]},"streamSettings":{"network":"tcp","security":"tls","tlsSettings":{"serverName":host,"useSystemCA":True,"certificates":[{"certificateFile":str(root/"cert.pem"),"usage":"verify"}]},"sockopt":{"interface":"lo","domainStrategy":"ForceIP"}}}
    config={"log":{"loglevel":"info"},
      "api":{"tag":"api","services":["WRBEndpointService"],"wrbEndpointToken":token},
      "inbounds":[{"tag":"api","listen":"127.0.0.1","port":19480,"protocol":"dokodemo-door","settings":{"address":"127.0.0.1"}}]+[{"tag":"s"+str(i),"listen":"127.0.0.1","port":19481+i,"protocol":"socks","settings":{"auth":"noauth","udp":True}} for i in range(4)],
      "outbounds":[{"tag":"blocked","protocol":"blackhole"}]+[outbound(tag,24444 if i==2 else 24443) for i,tag in enumerate(tags)],
      "routing":{"rules":[{"type":"field","inboundTag":["api"],"outboundTag":"api"}]+[{"type":"field","inboundTag":["s"+str(i)],"outboundTag":tag} for i,tag in enumerate(tags)]},
      "dns":{"hosts":{"full:"+host:[old]},"servers":["localhost"],"disableFallbackIfMatch":True},
      "metrics":{"listen":"127.0.0.1:19488"},
      "observatory":{"subjectSelector":tags,"probeUrls":["https://127.0.0.1:24445/"],"probeTimeout":"5s","probeInterval":"1s","probeFailureInterval":"1s","probeRecoveryInterval":"1s","enableConcurrency":True}}
    client=core("client",config)
    wait_for(lambda: all(metrics().get(t,{}).get("alive",False) for t in tags),35)
    assert rpc_call("Inspect",tags)["addresses"]=={t:host for t in tags}
    healthy_error=rpc_call("Replace",[tags[2]],host,new,False)
    assert "not confirmed down" in healthy_error,healthy_error
    assert rpc_call("Inspect",[tags[2]])["addresses"][tags[2]]==host
    print("PASS healthy endpoint refused")
    persistent=socks(19483,24447)
    persistent.sendall(b"before");assert persistent.recv(6)==b"before"
    stop(original)
    wait_for(lambda: all(metrics().get(t,{}).get("consecutive_failures",0)>=2 for t in (tags[0],tags[1],tags[3])) and metrics().get(tags[2],{}).get("alive",False),25)
    fail=rpc_call("Replace",[tags[3]],host,missing,False)
    assert "candidate application probe failed" in fail,fail
    assert rpc_call("Inspect",[tags[3]])["addresses"][tags[3]]==host
    print("PASS failed candidate retains old endpoint")
    result=rpc_call("Replace",tags[:2],host,new)
    assert result["status"]=="committed",result
    assert rpc_call("Inspect",tags)["addresses"]=={tags[0]:new,tags[1]:new,tags[2]:host,tags[3]:host}
    assert client.poll() is None and peer.poll() is None and candidate.poll() is None
    for port in [19481,19482]:
        with socks(port,24447) as s:
            s.sendall(b"new");assert s.recv(3)==b"new"
    persistent.sendall(b"after");assert persistent.recv(5)==b"after"
    persistent.close()
    wait_for(lambda: all(metrics().get(t,{}).get("alive",False) for t in tags[:3]),10)
    print("PASS atomic two-path commit, same-domain peer untouched, persistent flow alive, new SOCKS connections work, health recovered, Core PID unchanged")
finally:
    for p in reversed(processes): stop(p)
    for f in logs:
        f.seek(0)
        data=f.read()
        print("=== "+str(f.name)+" ===")
        print(data[-22000:])
        f.close()
    for ip in [old,new,missing]:
        subprocess.run(["ip","addr","del",ip+"/32","dev","lo"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
