import json, os, time, hashlib, secrets, threading, base64, struct, socket
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

ROOT = os.path.dirname(os.path.abspath(__file__))
USERS_FILE = os.path.join(ROOT, 'users.json')
SESSIONS = {}  # token -> {email, username, last, x,y,z,yaw,mode}
WS_CLIENTS = {}  # token -> ws_handler
CHAT = []  # recent chat messages
LOCK = threading.Lock()

def load_users():
    if not os.path.exists(USERS_FILE): return {}
    try:
        with open(USERS_FILE, 'r', encoding='utf-8') as f: return json.load(f)
    except Exception: return {}

def save_users(users):
    tmp = USERS_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f: json.dump(users, f)
    os.replace(tmp, USERS_FILE)

def hash_pw(password, salt=None):
    salt = salt or secrets.token_hex(16)
    h = hashlib.sha256((salt + ':' + password).encode('utf-8')).hexdigest()
    return salt + '$' + h

def check_pw(password, stored):
    try: salt, _ = stored.split('$', 1)
    except Exception: return False
    return hash_pw(password, salt) == stored

def json_body(handler):
    n = int(handler.headers.get('Content-Length', '0') or '0')
    raw = handler.rfile.read(n) if n > 0 else b'{}'
    try: return json.loads(raw.decode('utf-8'))
    except Exception: return {}

def send_json(handler, code, obj):
    data = json.dumps(obj).encode('utf-8')
    handler.send_response(code)
    handler.send_header('Content-Type', 'application/json; charset=utf-8')
    handler.send_header('Cache-Control', 'no-store')
    handler.send_header('Content-Length', str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)

def get_token(handler):
    auth = handler.headers.get('Authorization', '')
    if auth.lower().startswith('bearer '): return auth.split(None, 1)[1].strip()
    return ''

def clean_sessions():
    now = time.time()
    dead = [t for t, s in SESSIONS.items() if now - s.get('last', 0) > 30]
    for t in dead:
        SESSIONS.pop(t, None)
        WS_CLIENTS.pop(t, None)

def presence_payload(token=None):
    clean_sessions()
    me = SESSIONS.get(token) if token else None
    players = []
    seen=set()
    for t, sess in sorted(SESSIONS.items(), key=lambda kv: kv[1].get('last',0), reverse=True):
        if token and t == token: continue
        name=sess['username']
        if name.lower() in seen: continue
        seen.add(name.lower())
        players.append({'username': name, 'x': sess['x'], 'y': sess['y'], 'z': sess['z'], 'yaw': sess['yaw'], 'mode': sess['mode']})
    return {'ok': True, 'players': players, 'count': len(players) + (1 if me else 0)}

def broadcast_presence():
    with LOCK:
        tokens = list(WS_CLIENTS.keys())
        payloads = {t: json.dumps({'type':'presence', **presence_payload(t)}) for t in tokens}
    for t, msg in payloads.items():
        ws = WS_CLIENTS.get(t)
        if ws: ws.ws_send(msg)

class WSHandler:
    def __init__(self, conn, token):
        self.conn = conn
        self.token = token
        self.alive = True
    def ws_send(self, text):
        if not self.alive: return
        data = text.encode('utf-8')
        frame = bytearray([0x81])
        n = len(data)
        if n < 126: frame.append(n)
        elif n < 65536: frame += bytes([126]) + struct.pack('!H', n)
        else: frame += bytes([127]) + struct.pack('!Q', n)
        frame += data
        try: self.conn.sendall(frame)
        except Exception: self.alive = False
    def read_exact(self, n):
        buf=b''
        while len(buf)<n:
            chunk=self.conn.recv(n-len(buf))
            if not chunk: raise ConnectionError('closed')
            buf+=chunk
        return buf
    def run(self):
        conn=self.conn
        try:
            conn.settimeout(30)
            while self.alive:
                hdr=self.read_exact(2)
                b1,b2=hdr[0],hdr[1]
                op=b1 & 0x0f
                masked=b2 & 0x80
                n=b2 & 0x7f
                if n==126: n=struct.unpack('!H', self.read_exact(2))[0]
                elif n==127: n=struct.unpack('!Q', self.read_exact(8))[0]
                mask=self.read_exact(4) if masked else b''
                payload=bytearray(self.read_exact(n))
                if masked:
                    for i in range(len(payload)): payload[i]^=mask[i%4]
                if op==0x8: break
                if op==0x9: # ping
                    try: conn.sendall(bytes([0x8a, len(payload)]) + payload)
                    except Exception: break
                    continue
                if op!=0x1: continue
                try: msg=json.loads(payload.decode('utf-8'))
                except Exception: continue
                mtype=msg.get('type')
                with LOCK:
                    clean_sessions()
                    sess=SESSIONS.get(self.token)
                    if not sess: break
                    sess['last']=time.time()
                    if mtype=='update':
                        for k in ('x','y','z','yaw'):
                            try: sess[k]=float(msg.get(k, sess.get(k,0)))
                            except Exception: pass
                        mode=str(msg.get('mode','walk'))
                        if mode in ('walk','car','menu','boat'): sess['mode']=mode
                if mtype=='chat':
                    text=str(msg.get('text','')).strip()[:200]
                    if text:
                        entry={'type':'chat','user':sess['username'],'text':text,'ts':time.time()}
                        with LOCK:
                            CHAT.append(entry)
                            if len(CHAT)>50: del CHAT[:-50]
                            targets=list(WS_CLIENTS.values())
                        out=json.dumps(entry)
                        for w in targets:
                            if w: w.ws_send(out)
                    continue
                if mtype in ('update','ping','presence'):
                    with LOCK:
                        payload_now=json.dumps({'type':'presence', **presence_payload(self.token)})
                    self.ws_send(payload_now)
                    broadcast_presence()
        except Exception:
            pass
        finally:
            self.alive=False
            with LOCK:
                WS_CLIENTS.pop(self.token, None)
            try: self.conn.close()
            except Exception: pass

class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=ROOT, **kwargs)
    def log_message(self, fmt, *args): pass

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == '/ws':
            return self.handle_ws()
        if parsed.path == '/api/me': return self.api_me()
        if parsed.path == '/api/presence': return self.api_presence()
        return super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == '/api/signup': return self.api_signup()
        if parsed.path == '/api/signin': return self.api_signin()
        if parsed.path == '/api/update': return self.api_update()
        if parsed.path == '/api/logout': return self.api_logout()
        send_json(self, 404, {'error': 'Not found'})

    def handle_ws(self):
        key = self.headers.get('Sec-WebSocket-Key')
        token = ''
        # token may be in query ?token=...
        q = urlparse(self.path).query
        for part in q.split('&'):
            if part.startswith('token='): token = part.split('=',1)[1]
        if not key or not token:
            return send_json(self, 400, {'error':'Bad websocket request'})
        with LOCK:
            clean_sessions()
            if token not in SESSIONS: return send_json(self, 401, {'error':'Not signed in'})
        accept = base64.b64encode(hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
        self.send_response(101)
        self.send_header('Upgrade', 'websocket')
        self.send_header('Connection', 'Upgrade')
        self.send_header('Sec-WebSocket-Accept', accept)
        self.end_headers()
        ws = WSHandler(self.connection, token)
        with LOCK:
            old = WS_CLIENTS.get(token)
            if old: old.alive=False
            WS_CLIENTS[token]=ws
        ws.ws_send(json.dumps({'type':'presence', **presence_payload(token)}))
        with LOCK:
            hist=list(CHAT[-20:])
        for m in hist: ws.ws_send(json.dumps(m))
        ws.run()
        # prevent SimpleHTTPRequestHandler from closing connection again badly
        self.close_connection = True

    def api_signup(self):
        body = json_body(self)
        email = str(body.get('email', '')).strip().lower()
        username = str(body.get('username', '')).strip()
        password = str(body.get('password', ''))
        if not email or '@' not in email or len(email) > 120: return send_json(self, 400, {'error': 'Valid email required'})
        if not username or len(username) < 2 or len(username) > 24: return send_json(self, 400, {'error': 'Username must be 2-24 characters'})
        if len(password) < 4 or len(password) > 120: return send_json(self, 400, {'error': 'Password must be at least 4 characters'})
        with LOCK:
            users = load_users()
            if email in users: return send_json(self, 400, {'error': 'Email already registered'})
            for u in users.values():
                if str(u.get('username','')).lower() == username.lower(): return send_json(self, 400, {'error': 'Username already taken'})
            users[email] = {'email': email, 'username': username, 'password': hash_pw(password), 'created': time.time()}
            save_users(users)
            for t,u in list(SESSIONS.items()):
                if u.get('email')==email: SESSIONS.pop(t, None); WS_CLIENTS.pop(t, None)
            token = secrets.token_hex(24)
            SESSIONS[token] = {'email': email, 'username': username, 'last': time.time(), 'x':0,'y':0,'z':0,'yaw':0,'mode':'walk'}
        send_json(self, 200, {'ok': True, 'token': token, 'user': {'email': email, 'username': username}})

    def api_signin(self):
        body = json_body(self)
        email = str(body.get('email', '')).strip().lower()
        password = str(body.get('password', ''))
        with LOCK:
            users = load_users()
            user = users.get(email)
            if not user or not check_pw(password, user.get('password', '')): return send_json(self, 401, {'error': 'Invalid email or password'})
            for t,u in list(SESSIONS.items()):
                if u.get('email')==email: SESSIONS.pop(t, None); WS_CLIENTS.pop(t, None)
            token = secrets.token_hex(24)
            SESSIONS[token] = {'email': email, 'username': user['username'], 'last': time.time(), 'x':0,'y':0,'z':0,'yaw':0,'mode':'walk'}
        send_json(self, 200, {'ok': True, 'token': token, 'user': {'email': email, 'username': user['username']}})

    def api_me(self):
        token = get_token(self)
        with LOCK:
            clean_sessions()
            s = SESSIONS.get(token)
            if not s: return send_json(self, 401, {'error': 'Not signed in'})
            s['last'] = time.time()
        send_json(self, 200, {'ok': True, 'user': {'email': s['email'], 'username': s['username']}})

    def api_update(self):
        token = get_token(self)
        body = json_body(self)
        with LOCK:
            clean_sessions()
            s = SESSIONS.get(token)
            if not s: return send_json(self, 401, {'error': 'Not signed in'})
            s['last'] = time.time()
            for k in ('x','y','z','yaw'):
                try: s[k] = float(body.get(k, s.get(k, 0)))
                except Exception: pass
            mode = str(body.get('mode','walk'))
            if mode in ('walk','car','menu','boat'): s['mode'] = mode
        send_json(self, 200, {'ok': True})

    def api_presence(self):
        token = get_token(self)
        with LOCK:
            clean_sessions()
            me = SESSIONS.get(token)
            if me: me['last'] = time.time()
            payload = presence_payload(token)
        send_json(self, 200, payload)

    def api_logout(self):
        token = get_token(self)
        with LOCK:
            SESSIONS.pop(token, None)
            ws = WS_CLIENTS.pop(token, None)
            if ws: ws.alive=False
        send_json(self, 200, {'ok': True})

if __name__ == '__main__':
    srv = ThreadingHTTPServer(('127.0.0.1', 8089), Handler)
    print('NOVAVERSE multiplayer server on http://127.0.0.1:8089')
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
