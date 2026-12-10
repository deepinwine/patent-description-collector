import http.client, ssl, urllib.parse, subprocess, tempfile, pathlib, time, json

class AccessLimited(Exception):pass
class NetworkFailure(Exception):pass

class PersistentHTTP:
 def __init__(self,factory=None):
  self.connection=None;self.factory=factory or (lambda:http.client.HTTPSConnection('patents.google.com',timeout=45,context=ssl.create_default_context()))
 def close(self):
  if self.connection:self.connection.close()
  self.connection=None
 def request(self,url):
  current_url=url
  for _ in range(4):
   parsed=urllib.parse.urlsplit(current_url)
   if parsed.scheme!='https' or parsed.hostname!='patents.google.com':raise ValueError('Unexpected source URL')
   try:
    if self.connection is None:self.connection=self.factory()
    self.connection.request('GET',parsed.path+('?' + parsed.query if parsed.query else ''),headers={'User-Agent':'Mozilla/5.0','Connection':'keep-alive'})
    response=self.connection.getresponse();body=response.read();status=response.status
    if response.will_close:self.close()
    if status in (301,302,303,307,308):
     location=response.getheader('Location') if hasattr(response,'getheader') else None
     if location:
      next_url=urllib.parse.urljoin(current_url,location)
      next_parsed=urllib.parse.urlsplit(next_url)
      if next_parsed.scheme=='https' and next_parsed.hostname=='patents.google.com':
       current_url=next_url
       continue
    return 0,status,body,''
   except (OSError,http.client.HTTPException) as e:
    self.close();return (35 if isinstance(e,ssl.SSLError) else 28 if isinstance(e,TimeoutError) else 56),0,b'',str(e)[:1000]
  return 0,status,body,''

def curl_request(url):
 with tempfile.TemporaryDirectory(prefix='ocf-fetch-') as temp:
  body=pathlib.Path(temp)/'body.html'
  result=subprocess.run(['/usr/bin/curl','--silent','--show-error','--location','--connect-timeout','15','--max-time','45','--user-agent','Mozilla/5.0','--output',str(body),'--write-out','%{http_code}',url],capture_output=True)
  code=int(result.stdout.decode().strip() or '0')
  return result.returncode,code,body.read_bytes() if body.exists() else b'',result.stderr.decode(errors='replace')[:1000]

def retrieve(url,request,pause=time.sleep):
 events=[]
 for attempt in range(1,4):
  rc,code,body,detail=request(url);events.append({'attempt':attempt,'curl_exit':rc,'http_status':code,'bytes':len(body),'detail':detail})
  if code in (403,429,503):raise AccessLimited(json.dumps(events,ensure_ascii=False))
  if rc==0:return {'http_status':code,'body':body,'events':events}
  if rc not in (6,7,18,28,35,52,55,56):break
  if attempt<3:pause(3*attempt)
 raise NetworkFailure(json.dumps(events,ensure_ascii=False))
