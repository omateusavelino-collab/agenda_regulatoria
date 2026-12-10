#!/usr/bin/env python3
"""Extrai a Agenda Regulatoria do Power BI publico do MCom e grava agenda_regulatoria.json.

Resiliente a republicacao do painel: a cada execucao
  1. le o link atual do Power BI na propria pagina do gov.br (API Plone/Volto);
  2. descobre model_id / dataset_id pela API publica do Power BI;
  3. escolhe automaticamente a tabela da agenda mais recente (ex.: 2026-2027 -> proximo ciclo).
O formato do JSON de saida nao mudou (so foram acrescentados campos novos).
"""
import base64, gzip, json, re, sys, time, uuid, zlib, urllib.request, urllib.error
from pathlib import Path
from datetime import datetime, timezone
HERE=Path(__file__).resolve().parent
ROOT=HERE.parent
CFG_PATH=HERE/'agenda_config.json'
CFG=json.loads(CFG_PATH.read_text(encoding='utf-8'))
UA='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36'
PBI_RE=re.compile(r'app\.powerbi\.com/view\?r=([A-Za-z0-9_=-]+)')
TABLE_RE=re.compile(r'^Agenda Regulat[óo]ria\s+(\d{4})(?:\s*[-–]\s*(\d{4}))?$')

def log(*a): print(*a, file=sys.stderr, flush=True)

def decode_body(raw, encoding=''):
    """Descomprime gzip/deflate (pelo header ou pela assinatura dos bytes) e devolve texto utf-8."""
    enc=(encoding or '').lower()
    try:
      if 'gzip' in enc or raw[:2]==b'\x1f\x8b': raw=gzip.decompress(raw)
      elif 'deflate' in enc:
        try: raw=zlib.decompress(raw)
        except zlib.error: raw=zlib.decompress(raw,-zlib.MAX_WBITS)
    except Exception as e:
      log(f"AVISO: falha ao descomprimir resposta ({e}).")
    return raw.decode('utf-8-sig')

def call(url, method='GET', payload=None, key=None, retries=3):
    headers={
      'User-Agent':UA, 'Accept':'application/json, text/plain, */*',
      'Accept-Encoding':'gzip, deflate',
      'Origin':'https://app.powerbi.com','Referer':'https://app.powerbi.com/',
      'ActivityId':str(uuid.uuid4()),'RequestId':str(uuid.uuid4()),
      'X-PowerBI-ResourceKey':key or CFG['resource_key']
    }
    data=None
    if payload is not None:
      data=json.dumps(payload,separators=(',',':'),ensure_ascii=False).encode('utf-8')
      headers['Content-Type']='application/json'
    req=urllib.request.Request(url,data=data,headers=headers,method=method)
    last=None
    for attempt in range(1,retries+1):
      try:
        with urllib.request.urlopen(req,timeout=90) as r:
          return json.loads(decode_body(r.read(), r.headers.get('Content-Encoding')))
      except urllib.error.HTTPError as e:
        body=e.read().decode('utf-8','replace')[:500]
        log(f"HTTP {e.code} em {method} {url.split('?')[0]} (tentativa {attempt}/{retries}). "
            f"WWW-Authenticate={e.headers.get('WWW-Authenticate')!r} Corpo={body!r}")
        last=e
        if e.code not in (429,500,502,503,504): break   # 401/403/404 nao adianta repetir
      except urllib.error.URLError as e:
        log(f"Erro de rede (tentativa {attempt}/{retries}): {e}"); last=e
      time.sleep(5*attempt)
    raise last

# ---------- 1) link atual do Power BI (publicado na pagina do gov.br) ----------
def discover_link():
    """Devolve (resource_key, url) do iframe do Power BI na pagina, ou None."""
    try:
      req=urllib.request.Request(CFG['page_api'],headers={'User-Agent':UA,'Accept':'application/json','Accept-Encoding':'gzip, deflate'})
      with urllib.request.urlopen(req,timeout=60) as r: txt=decode_body(r.read(), r.headers.get('Content-Encoding'))
    except Exception as e:
      log(f"AVISO: nao consegui ler a pagina do gov.br ({e}); uso o link do agenda_config.json."); return None
    for m in PBI_RE.finditer(txt):
      b64=m.group(1)
      try:
        k=json.loads(base64.b64decode(b64+'='*(-len(b64)%4)))['k']
        return k, 'https://app.powerbi.com/view?r='+b64
      except Exception: continue
    log("AVISO: pagina lida, mas sem link do Power BI; uso o agenda_config.json."); return None

def sync_link():
    found=discover_link()
    if not found: return
    k,url=found
    if k!=CFG['resource_key']:
      log(f"LINK NOVO do Power BI detectado: {CFG['resource_key']} -> {k}")
      CFG.update(resource_key=k, report_id=k, powerbi_url=url)
      CFG_PATH.write_text(json.dumps(CFG,ensure_ascii=False,indent=2),encoding='utf-8')

# ---------- 2) modelo / dataset / tabela ----------
def model_info():
    u=f"{CFG['api_base']}/public/reports/{CFG['report_id']}/modelsAndExploration?preferReadOnlySession=true"
    try:
      return call(u)
    except Exception as e:
      log(f"AVISO: modelsAndExploration falhou ({e}); sigo com IDs do agenda_config.json.")
      return {}

def pick_table(model_id):
    """Escolhe a tabela 'Agenda Regulatoria AAAA-AAAA' mais recente do modelo."""
    fallback=CFG['table']
    if not CFG.get('auto_table',True): return fallback
    try:
      sch=call(f"{CFG['api_base']}/public/reports/conceptualschema",'POST',{'modelIds':[model_id]})
      names=[e['Name'] for s in sch.get('schemas',[]) for e in s['schema'].get('Entities',[])]
    except Exception as e:
      log(f"AVISO: conceptualschema falhou ({e}); uso tabela '{fallback}'."); return fallback
    cands=[]
    for n in names:
      m=TABLE_RE.match(n)
      if m: cands.append((int(m.group(2) or m.group(1)),int(m.group(1)),n))
    if not cands:
      log(f"AVISO: nenhuma tabela de agenda reconhecida em {names}; uso '{fallback}'."); return fallback
    best=max(cands)[2]
    if best!=fallback: log(f"Tabela da agenda mais recente: '{best}' (antes: '{fallback}')")
    return best

# ---------- 3) consultas ----------
def _swap(o,old,new):
    if isinstance(o,dict): return {k:_swap(v,old,new) for k,v in o.items()}
    if isinstance(o,list): return [_swap(v,old,new) for v in o]
    if isinstance(o,str): return o.replace(old,new)
    return o

def query_template(name, ctx):
    q=json.loads((HERE/name).read_text(encoding='utf-8'))
    old_table=next(iter(re.findall(r'"Entity":"([^"]+)"',json.dumps(q,ensure_ascii=False,separators=(',',':')))),CFG['table'])
    q=_swap(q,old_table,ctx['table'])
    q['modelId']=ctx['model_id']
    for qq in q.get('queries',[]):
      if ctx.get('dataset_id'): qq.setdefault('ApplicationContext',{})['DatasetId']=ctx['dataset_id']
    return q

def query(q):
    return call(f"{CFG['api_base']}/public/reports/querydata?synchronous=true",'POST',q)

def extract_rows(resp):
    results=resp.get('results') or []
    if not results: return []
    data=results[0].get('result',{}).get('data',{})
    select=data.get('descriptor',{}).get('Select',[])
    names=[x.get('Name','') for x in select]
    ds=data.get('dsr',{}).get('DS',[{}])[0]
    dm0=ds.get('PH',[{}])[0].get('DM0',[])
    if not dm0: return []
    schema=dm0[0].get('S',[])
    dicts=ds.get('ValueDicts',{})
    # Map physical Power BI group/measure names to semantic descriptor columns.
    phys_to_sem=[]
    for col in schema:
        n=col.get('N','')
        if n.startswith('G'):
            gi=int(n[1:]); sem=gi+1  # G0=descricao, G1=instrumento, G2=fase
        elif n.startswith('M'):
            sem=0                    # M0=#
        else: sem=len(phys_to_sem)
        phys_to_sem.append(sem)
    rows=[]; prev=[None]*len(schema)
    for ri,dm in enumerate(dm0):
        raw=dm.get('C',[]); mask=dm.get('R',0); vi=0; vals=[]
        for ci,col in enumerate(schema):
            if ri>0 and (mask & (1<<ci)): v=prev[ci]
            else:
                if vi < len(raw): v=raw[vi]; vi+=1
                else: v=dm.get(col.get('N'))
                dn=col.get('DN')
                if dn and isinstance(v,int) and dn in dicts and 0 <= v < len(dicts[dn]): v=dicts[dn][v]
            vals.append(v)
        prev=vals
        out=[None]*len(names)
        for ci,v in enumerate(vals):
            si=phys_to_sem[ci]
            if si < len(out): out[si]=v
        rows.append(dict(zip(names,out)))
    return rows

def extract_scalar_values(resp, suffix):
    results=resp.get('results') or []
    if not results: return []
    data=results[0].get('result',{}).get('data',{})
    names=[x.get('Name','') for x in data.get('descriptor',{}).get('Select',[])]
    ds=data.get('dsr',{}).get('DS',[{}])[0]
    dm0=ds.get('PH',[{}])[0].get('DM0',[])
    target=next((i for i,n in enumerate(names) if n.endswith(suffix)),0)
    vals=[]
    for dm in dm0:
        key=f'G{target}'
        if key in dm: vals.append(dm[key])
        elif target==0 and 'G0' in dm: vals.append(dm['G0'])
    return vals

def compact(row):
    def get(pred):
      for k,v in row.items():
        if pred(k): return v
    return {
      'numero': get(lambda k:k.startswith('Sum(') and k.endswith('.#)')),
      'descricao': get(lambda k:k.endswith('.Descrição')),
      'instrumento': get(lambda k:k.endswith('.Instrumento')),
      'fase': get(lambda k:k.endswith('.Fase'))
    }

def previous_json():
    try: return json.loads((ROOT/'agenda_regulatoria.json').read_text(encoding='utf-8'))
    except Exception: return {}

def main():
  sync_link()
  info=model_info(); models=info.get('models') or []
  model=models[0] if models else {}
  ctx={'model_id':model.get('id') or CFG['model_id'], 'dataset_id':model.get('dbName') or CFG.get('dataset_id')}
  ctx['table']=pick_table(ctx['model_id'])
  agenda_label=(re.search(r'(\d{4}(?:\s*[-–]\s*\d{4})?)\s*$',ctx['table']) or [None,ctx['table']])[1].replace(' ','')
  log(f"model_id={ctx['model_id']} dataset_id={ctx['dataset_id']} tabela={ctx['table']!r}")

  resp=query(query_template('query_full.json',ctx))
  raw=extract_rows(resp)
  items=[compact(r) for r in raw]
  items=[x for x in items if x.get('descricao')]
  if len(items)<15: raise RuntimeError(f'Consulta retornou somente {len(items)} iniciativas; arquivo anterior foi preservado para evitar publicação incompleta.')

  prev=previous_json()
  # Temas: consulta separada; se falhar, reaproveita a lista anterior em vez de derrubar a atualizacao.
  temas=[]
  try:
    tema_resp=query(query_template('query_temas.json',ctx))
    for v in extract_scalar_values(tema_resp,'.Tema'):
      if v is not None and v not in temas: temas.append(v)
  except Exception as e:
    log(f"AVISO: consulta de temas falhou ({e}); mantendo temas anteriores.")
  if not temas: temas=prev.get('temas',[])

  last_refresh=model.get('LastRefreshTime') or prev.get('bi_ultima_atualizacao')
  por_fase={}
  for x in items: por_fase[x.get('fase') or 'Sem fase']=por_fase.get(x.get('fase') or 'Sem fase',0)+1
  out={
    'schema_version':1,
    'fonte':'Power BI público - Agenda Regulatória MCom',
    'fonte_url':CFG['source_page'], 'powerbi_url':CFG['powerbi_url'],
    'extraido_em_utc':datetime.now(timezone.utc).isoformat(timespec='seconds'),
    'bi_ultima_atualizacao':last_refresh,
    'agenda':agenda_label, 'total':len(items),
    # chaves originais mantidas; 'por_fase' e 'concluido' sao acrescimos (ex.: iniciativas concluidas em 2027)
    'resumo':{'em_andamento':por_fase.get('Em andamento',0),'a_iniciar':por_fase.get('A iniciar',0),
              'concluido':por_fase.get('Concluído',0),'por_fase':por_fase},
    'temas':temas, 'iniciativas':items
  }
  tmp=ROOT/'agenda_regulatoria.json.tmp'; final=ROOT/'agenda_regulatoria.json'
  tmp.write_text(json.dumps(out,ensure_ascii=False,indent=2),encoding='utf-8'); tmp.replace(final)
  print(f"OK: {len(items)} iniciativas ({agenda_label}); fases={por_fase}; BI atualizado em {last_refresh}")

if __name__=='__main__': main()
