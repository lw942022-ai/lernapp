#!/usr/bin/env python3
"""Shared group games. Serve behind HTTPS, use a persistent data directory."""
import os, json, sqlite3, secrets, hashlib, hmac, time, random, re, threading
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, unquote
ROOT=Path(__file__).resolve().parent
DB=Path(os.environ.get('LERNAPP_DB',str(ROOT/'online-data'/'gruppen.sqlite3')))
DB.parent.mkdir(parents=True,exist_ok=True)
LOCK=threading.RLock()
N=10

def connect():
 c=sqlite3.connect(DB,timeout=10);c.row_factory=sqlite3.Row;c.execute('PRAGMA foreign_keys=ON');return c
with connect() as c:
 c.executescript('''CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY, name TEXT UNIQUE COLLATE NOCASE, salt TEXT NOT NULL, hash TEXT NOT NULL);
 CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, uid TEXT REFERENCES users(id) ON DELETE CASCADE, expires INTEGER);
 CREATE TABLE IF NOT EXISTS groups(id TEXT PRIMARY KEY, name TEXT, owner TEXT REFERENCES users(id), code TEXT UNIQUE);
 CREATE TABLE IF NOT EXISTS members(gid TEXT REFERENCES groups(id) ON DELETE CASCADE, uid TEXT REFERENCES users(id) ON DELETE CASCADE, PRIMARY KEY(gid,uid));
 CREATE TABLE IF NOT EXISTS games(id TEXT PRIMARY KEY, gid TEXT REFERENCES groups(id) ON DELETE CASCADE, host TEXT REFERENCES users(id), created INTEGER, status TEXT, questions TEXT);
 CREATE TABLE IF NOT EXISTS players(game TEXT REFERENCES games(id) ON DELETE CASCADE, uid TEXT REFERENCES users(id), idx INTEGER DEFAULT 0, score INTEGER DEFAULT 0, PRIMARY KEY(game,uid));''')

def req(ok,msg):
 if not ok: raise ValueError(msg)
def token():return secrets.token_urlsafe(24)
def digest(p,s):return hashlib.pbkdf2_hmac('sha256',p.encode(),bytes.fromhex(s),310000).hex()
def session_hash(t):return hashlib.sha256(t.encode()).hexdigest()
BANK=json.loads((ROOT/'spielaufgaben.json').read_text())
MODES={'duel':'Quiz-Duell','race':'Lernrennen','speed':'60-Sekunden-Challenge'}
with connect() as c:
 for table,col,typ in [('games','config',"TEXT DEFAULT '{}'"),('games','begins','REAL DEFAULT 0'),('games','round','INTEGER DEFAULT 0'),('games','round_start','REAL DEFAULT 0'),('players','ready','INTEGER DEFAULT 0'),('players','correct','INTEGER DEFAULT 0'),('players','finish','REAL DEFAULT 0'),('players','reward','INTEGER DEFAULT 0')]:
  if col not in [r[1] for r in c.execute('PRAGMA table_info('+table+')')]:c.execute(f'ALTER TABLE {table} ADD COLUMN {col} {typ}')
 # Old games lack the new timing/settings rules.
 c.execute("UPDATE games SET status='cancelled' WHERE config='{}' AND status IN ('waiting','playing')")

def config(g):return json.loads(g['config'] or '{}')
def make_game(d):
 mode=d.get('mode','duel');grade=d.get('grade',7);subject=d.get('subject','mix');difficulty=d.get('difficulty','Mittel');count=d.get('count',10);limit=d.get('limit',30)
 req(mode in MODES and type(grade) is int and 1<=grade<=13 and (subject=='mix' or subject in BANK),'Ungültige Spielauswahl.')
 req(difficulty in ('Leicht','Mittel','Schwer') and type(count) is int and count in (5,10,20,30,50) and type(limit) is int and limit in (15,30,60),'Ungültige Einstellungen.')
 pools=[v['grades'].get(str(grade),[]) for k,v in BANK.items() if subject=='mix' or k==subject];pool=[q for ps in pools for q in ps];req(pool,'Dieses Fach ist in dieser Klasse nicht verfügbar.')
 # Distinct prompts where possible; speed mode may exhaust its bank and finish early.
 unique={q['text']+'|'+str(q['options'][q['correct']]):q for q in pool};pool=list(unique.values());random.shuffle(pool)
 total=min(100 if mode=='speed' else count*2 if mode=='race' else count,len(pool));req(total>=2,'Zu wenige unterschiedliche Aufgaben für diese Auswahl.')
 # Difficulty controls time pressure; school content comes from the chosen grade.
 if mode!='speed':limit=min(limit,15) if difficulty=='Schwer' else max(limit,30) if difficulty=='Leicht' else limit
 qs=[]
 for q in pool[:total]:
  opts=q['options'][:];correct=opts[q['correct']];random.shuffle(opts);qs.append({'text':q['text'],'options':opts,'correct':opts.index(correct)})
 return {'mode':mode,'grade':grade,'subject':subject,'subject_name':'Fächermix' if subject=='mix' else BANK[subject]['name'],'difficulty':difficulty,'count':total,'target':min(count,total) if mode=='race' else total,'limit':limit},qs

def finish_game(c,g):
 c.execute("UPDATE games SET status='done' WHERE id=? AND status='playing'",(g['id'],))
 rows=c.execute('SELECT * FROM players WHERE game=? ORDER BY score DESC, finish ASC, uid',(g['id'],)).fetchall()
 for r in rows:
  rank=1+sum(x['score']>r['score'] for x in rows);xp=r['correct']*5+20+({1:50,2:30,3:15}.get(rank,0));c.execute('UPDATE players SET reward=? WHERE game=? AND uid=?',(xp,g['id'],r['uid']))

def advance(c,g,now=None):
 now=time.time() if now is None else now
 if g['status']!='playing':return g
 cfg=config(g);n=len(json.loads(g['questions']));i=g['id'];mode=cfg['mode'];rows=c.execute('SELECT * FROM players WHERE game=?',(i,)).fetchall()
 if now<g['begins']:return g
 if mode=='duel':
  r=g['round'];st=g['round_start'];limit=cfg['limit']
  while r<n and (now>=st+limit or all(p['idx']>r for p in rows)):
   timed=now>=st+limit;st=st+limit if timed else now;r+=1;c.execute('UPDATE players SET idx=max(idx,?) WHERE game=?',(r,i));rows=c.execute('SELECT * FROM players WHERE game=?',(i,)).fetchall()
  c.execute('UPDATE games SET round=?,round_start=? WHERE id=?',(r,st,i))
  if r>=n:finish_game(c,g)
 elif mode=='speed':
  if now>=g['begins']+60 or all(p['idx']>=n for p in rows):finish_game(c,g)
 elif mode=='race':
  if any(p['correct']>=cfg['target'] for p in rows) or all(p['idx']>=n for p in rows) or now>=g['begins']+n*cfg['limit']:finish_game(c,g)
 return c.execute('SELECT * FROM games WHERE id=?',(i,)).fetchone()

def game_state(c,g,u):
 g=advance(c,g);cfg=config(g);n=len(json.loads(g['questions']));now=time.time();rows=c.execute('SELECT p.*,u.name FROM players p JOIN users u ON u.id=p.uid WHERE game=? ORDER BY p.rowid',(g['id'],)).fetchall();me=next((x for x in rows if x['uid']==u),None);done=g['status']=='done';q=None;idx=me['idx'] if me else 0;playing=g['status']=='playing';countdown=max(0,g['begins']-now) if playing else 0
 if me and playing and not countdown and idx<n and (cfg.get('mode')!='duel' or idx==g['round']):
  z=json.loads(g['questions'])[idx];q={'text':z['text'],'options':z['options']}
 end=(g['round_start']+cfg.get('limit',30) if cfg.get('mode')=='duel' else g['begins']+(60 if cfg.get('mode')=='speed' else n*cfg.get('limit',30))) if playing else 0
 return {'id':g['id'],'group':g['gid'],'host':g['host']==u,'status':g['status'],'joined':me is not None,'index':idx,'total':n,'question':q,'config':cfg,'starts_in':round(countdown,2),'seconds':max(0,int(end-now+0.99)) if playing else 0,'reward':me['reward'] if me and done else 0,'players':[{'name':r['name'],'me':r['uid']==u,'index':r['idx'],'score':r['score'],'correct':r['correct'],'ready':bool(r['ready']),'reward':r['reward'] if done else 0} for r in rows]}

def dispatch(c,d,t):
 action=d.get('action');now=int(time.time())
 if action in ('register','login'):
  name=str(d.get('name','')).strip();pw=d.get('password','');req(2<=len(name)<=24 and re.fullmatch(r'[\w .-]+',name,re.UNICODE),'Name: 2–24 Zeichen, Buchstaben, Zahlen, Leerzeichen, Punkt oder Bindestrich.');req(isinstance(pw,str) and 8<=len(pw)<=128,'Passwort: 8–128 Zeichen.')
  row=c.execute('SELECT * FROM users WHERE name=?',(name,)).fetchone()
  if action=='register':
   req(not row,'Name bereits vergeben.');uid=token();salt=secrets.token_hex(16);c.execute('INSERT INTO users VALUES(?,?,?,?)',(uid,name,salt,digest(pw,salt)))
  else:
   computed=digest(pw,row['salt'] if row else '0'*32);req(row and hmac.compare_digest(computed,row['hash']),'Anmeldung fehlgeschlagen.');uid=row['id'];name=row['name']
  t=token();c.execute('DELETE FROM sessions WHERE expires<?',(now,));c.execute('INSERT INTO sessions VALUES(?,?,?)',(session_hash(t),uid,now+86400));return {'token':t,'name':name}
 row=c.execute('SELECT u.* FROM sessions s JOIN users u ON u.id=s.uid WHERE s.token=? AND s.expires>?',(session_hash(t),now)).fetchone();req(row,'Bitte online anmelden.');u=row['id']
 if action=='logout':c.execute('DELETE FROM sessions WHERE token=?',(session_hash(t),));return {'ok':True}
 if action=='create_group':
  name=str(d.get('name','')).strip();req(1<=len(name)<=35,'Gruppenname: 1–35 Zeichen.');req(c.execute('SELECT count(*) FROM members WHERE uid=?',(u,)).fetchone()[0]<20,'Maximal 20 Gruppen.');gid=token();code=secrets.token_hex(8).upper();c.execute('INSERT INTO groups VALUES(?,?,?,?)',(gid,name,u,code));c.execute('INSERT INTO members VALUES(?,?)',(gid,u));return {'group':gid}
 if action=='join_group':
  code=str(d.get('code','')).strip().upper();g=c.execute('SELECT * FROM groups WHERE code=?',(code,)).fetchone();req(g,'Gruppencode nicht gefunden.');gid=g['id'];
  if not c.execute('SELECT 1 FROM members WHERE gid=? AND uid=?',(gid,u)).fetchone():
   req(c.execute('SELECT count(*) FROM members WHERE gid=?',(gid,)).fetchone()[0]<50,'Gruppe voll.');req(c.execute('SELECT count(*) FROM members WHERE uid=?',(u,)).fetchone()[0]<20,'Maximal 20 Gruppen.');c.execute('INSERT INTO members VALUES(?,?)',(gid,u))
  return {'group':gid}
 if action=='state':
  groups=[]
  for g in c.execute('SELECT g.* FROM groups g JOIN members m ON m.gid=g.id WHERE m.uid=? ORDER BY g.name',(u,)).fetchall():
   people=[{'name':p['name'],'me':p['id']==u} for p in c.execute('SELECT u.id,u.name FROM users u JOIN members m ON m.uid=u.id WHERE m.gid=? ORDER BY u.name',(g['id'],))];games=[game_state(c,x,u) for x in c.execute('SELECT * FROM games WHERE gid=? ORDER BY created DESC LIMIT 20',(g['id'],)).fetchall()];groups.append({'id':g['id'],'name':g['name'],'code':g['code'] if g['owner']==u else None,'members':people,'games':games})
  return {'name':row['name'],'groups':groups,'xp':c.execute('SELECT coalesce(sum(reward),0) FROM players WHERE uid=?',(u,)).fetchone()[0],'subjects':{k:{'name':v['name'],'grades':list(v['grades'])} for k,v in BANK.items()}}
 if action=='create_game':
  gid=str(d.get('group',''));req(c.execute('SELECT 1 FROM members WHERE gid=? AND uid=?',(gid,u)).fetchone(),'Nur Mitglieder dieser Gruppe dürfen spielen.')
  for old in c.execute("SELECT * FROM games WHERE gid=? AND status='playing'",(gid,)).fetchall():advance(c,old)
  req(c.execute("SELECT count(*) FROM games WHERE gid=? AND status IN ('waiting','playing')",(gid,)).fetchone()[0]<8,'Zu viele offene Spiele. Beende ein Spiel.');cfg,qs=make_game(d);i=token();c.execute('INSERT INTO games(id,gid,host,created,status,questions,config) VALUES(?,?,?,?,?,?,?)',(i,gid,u,now,'waiting',json.dumps(qs,ensure_ascii=False),json.dumps(cfg,ensure_ascii=False)));c.execute('INSERT INTO players(game,uid,ready) VALUES(?,?,1)',(i,u));return {'game':i}
 g=c.execute('SELECT * FROM games WHERE id=?',(str(d.get('game','')),)).fetchone();req(g,'Spiel nicht gefunden.');i=g['id'];req(c.execute('SELECT 1 FROM members WHERE gid=? AND uid=?',(g['gid'],u)).fetchone(),'Nur Mitglieder dieser Gruppe dürfen spielen.');g=advance(c,g);p=c.execute('SELECT * FROM players WHERE game=? AND uid=?',(i,u)).fetchone();cfg=config(g);n=len(json.loads(g['questions']))
 if action=='join_game':
  req(g['status']=='waiting','Spiel hat bereits begonnen.');req(p or c.execute('SELECT count(*) FROM players WHERE game=?',(i,)).fetchone()[0]<8,'Spiel voll.');c.execute('INSERT OR IGNORE INTO players(game,uid) VALUES(?,?)',(i,u))
 elif action=='ready':
  req(p and g['status']=='waiting','Keine offene Lobby.');c.execute('UPDATE players SET ready=? WHERE game=? AND uid=?',(int(not p['ready']),i,u))
 elif action=='cancel_game':
  req(g['host']==u and g['status'] in ('waiting','playing'),'Nur der Gastgeber kann das offene Spiel beenden.');c.execute("UPDATE games SET status='cancelled' WHERE id=?",(i,))
 elif action=='start_game':
  req(g['host']==u and g['status']=='waiting','Nur der Gastgeber kann starten.');rows=c.execute('SELECT * FROM players WHERE game=?',(i,)).fetchall();req(len(rows)>=2 and all(r['ready'] for r in rows),'Mindestens zwei Spieler, alle müssen bereit sein.');t0=time.time()+3;c.execute("UPDATE games SET status='playing',begins=?,round_start=? WHERE id=?",(t0,t0,i))
 elif action=='answer':
  t0=time.time();req(p and g['status']=='playing' and t0>=g['begins'] and p['idx']<n,'Keine offene Aufgabe.');idx=d.get('index');choice=d.get('choice');qs=json.loads(g['questions']);req(type(idx) is int and idx==p['idx'] and type(choice) is int and 0<=choice<len(qs[idx]['options']),'Antwort ungültig oder bereits abgegeben.');mode=cfg['mode'];req(mode!='duel' or idx==g['round'],'Warte auf die nächste Runde.');right=int(choice==qs[idx]['correct']);bonus=max(0,int(50*(1-(t0-g['round_start'])/cfg['limit']))) if mode=='duel' and right else 0;score=(100*right+bonus) if mode=='duel' else right
  c.execute('UPDATE players SET idx=idx+1,score=score+?,correct=correct+?,finish=? WHERE game=? AND uid=?',(score,right,t0,i,u));advance(c,g,t0)
 else:raise ValueError('Unbekannte Aktion.')
 return {'game':i}

# Basic per-IP limit for password attempts; put a managed reverse proxy/rate limiter in front in production.
ATTEMPTS={}
class Handler(BaseHTTPRequestHandler):
 def log_message(self,*args):pass
 def reply(self,status,body,mime='application/json; charset=utf-8'):
  if isinstance(body,dict):body=json.dumps(body,ensure_ascii=False).encode()
  self.send_response(status);self.send_header('Content-Type',mime);self.send_header('Content-Length',str(len(body)));self.send_header('X-Content-Type-Options','nosniff');self.send_header('Referrer-Policy','no-referrer');self.send_header('Cache-Control','no-store');self.end_headers();self.wfile.write(body)
 def do_GET(self):
  path=unquote(urlsplit(self.path).path);p=ROOT/'Start.html' if path in ('/','/Start.html') else ROOT/path.lstrip('/')
  if path not in ('/','/Start.html') and (p.parent!=ROOT/'Videos' or p.suffix!='.mp4'):return self.reply(404,{'error':'Nicht gefunden.'})
  if not p.is_file():return self.reply(404,{'error':'Nicht gefunden.'})
  self.reply(200,p.read_bytes(),'video/mp4' if p.suffix=='.mp4' else 'text/html; charset=utf-8')
 def do_POST(self):
  if self.path!='/api/gruppen':return self.reply(404,{'error':'Nicht gefunden.'})
  try:
   n=int(self.headers.get('Content-Length','0'));req(0<n<=8192 and self.headers.get('Content-Type','').startswith('application/json'),'Ungültige Anfrage.');d=json.loads(self.rfile.read(n));req(isinstance(d,dict),'Ungültige Anfrage.');t=self.headers.get('Authorization','').removeprefix('Bearer ')
   with LOCK:
    if d.get('action') in ('login','register'):
     now=time.time();ip=self.client_address[0];prior=[x for x in ATTEMPTS.get(ip,[]) if now-x<60];req(len(prior)<30,'Zu viele Anmeldeversuche. Bitte später erneut versuchen.');ATTEMPTS[ip]=prior+[now]
    with connect() as c:result=dispatch(c,d,t)
   self.reply(200,result)
  except (ValueError,TypeError,KeyError,AttributeError) as e:self.reply(400,{'error':str(e)})
  except (BrokenPipeError,ConnectionResetError):pass
  except Exception:self.reply(500,{'error':'Serverfehler.'})
if __name__=='__main__':
 port=int(os.environ.get('PORT','8080'));print(f'LernApp: Port {port}',flush=True);ThreadingHTTPServer(('0.0.0.0',port),Handler).serve_forever()
