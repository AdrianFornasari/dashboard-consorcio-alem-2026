#!/usr/bin/env python3
"""Carga asistida y local de liquidaciones a Dashboard Consorcios v1.4.

Dos etapas separadas: preparar -> aprobar/editar borrador -> publicar.
El PDF original NUNCA se copia dentro del sitio publicado.
"""
from __future__ import annotations
import argparse
import copy
import datetime as dt
import hashlib
import html
import json
import re
import shutil
import subprocess
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

MONTHS = 'Enero Febrero Marzo Abril Mayo Junio Julio Agosto Septiembre Octubre Noviembre Diciembre'.split()
SHORT = 'Ene Feb Mar Abr May Jun Jul Ago Sep Oct Nov Dic'.split()
MONEY = re.compile(r'(?<!\d)(-?\d{1,3}(?:\.\d{3})*,\d{2}|-?\d{1,3}(?:,\d{3})*\.\d{2}|-?\d+[,\.]\d{2})(?!\d)')
EUR = re.compile(r'\$\s*(-?\s*[\d.,]+)')
TOL = Decimal('0.03')


def cents(n):
    if n is None:return None
    if isinstance(n,bool):raise ValueError('Booleano no es monto')
    if isinstance(n,(int,float,Decimal)):
        return Decimal(str(n)).quantize(Decimal('0.01'))
    t = re.sub(r'[\s$]', '', str(n))
    if not t:raise ValueError('Monto vacío')
    if ',' in t and '.' in t:
        sep = ',' if t.rfind(',') > t.rfind('.') else '.'
    elif ',' in t:sep=','
    elif '.' in t and len(t.rsplit('.',1)[-1])==2:sep='.'
    else:sep=None
    if sep==',':t=t.replace('.','').replace(',','.')
    elif sep=='.':t=t.replace(',','')
    else:t=t.replace(',','').replace('.','')
    return Decimal(t).quantize(Decimal('0.01'))


def amt(n):return float(cents(n)) if n is not None else None

def parse_last(line):
    xs = MONEY.findall(line)
    return amt(xs[-1]) if xs else None


def sha(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read_pdf(path):
    try:import fitz
    except ImportError as exc:raise RuntimeError('Instalá dependencias: python -m pip install -r scripts/requirements_carga_v14.txt') from exc
    pdf=fitz.open(path)
    pages=[p.get_text('text',sort=True) for p in pdf]
    if not pages or sum(map(len,pages)) < 400:
        raise ValueError('PDF sin texto suficiente; posiblemente escaneado. Requiere extracción manual/OCR. No se infieren importes.')
    return pages


def detect_building(txt):
    up=txt.upper()
    alem='CONSORCIO ALEM' in up or 'EDIFICIO ALEM 1274' in up
    lagos='OV LAGOS 2797' in up or 'OVIDIO LAGOS 2797' in up
    if alem and not lagos:return 'alem-1274'
    if lagos and not alem:return 'lagos-2797'
    raise ValueError('No se pudo identificar con certeza el edificio en el PDF. Se detuvo: revisar/adaptar el extractor antes de cargar.')


def normalize_month(s):
    clean = re.sub('[^a-z]','', s.lower())
    lut={'ene':1,'feb':2,'mar':3,'abr':4,'may':5,'jun':6,'jul':7,'ago':8,'sep':9,'set':9,'oct':10,'nov':11,'dic':12}
    for key,num in lut.items():
        if clean.startswith(key):return num
    return None


def detect_period(text,building):
    if building=='lagos-2797':
        mt=re.search(r'EXPENSAS ORDINARIAS\s+([\wÁÉÍÓÚáéíóú]+)\s*/\s*(20\d\d)',text,re.I)
        if mt:
            m=normalize_month(mt.group(1));return f'{mt.group(2)}-{m:02d}' if m else None
    else:
        mt=re.search(r'Detalle de gastos, ingresos y saldos de\s+(.{3,18}?)\s+(20\d\d)',text,re.I)
        if mt:
            m=normalize_month(mt.group(1));return f'{mt.group(2)}-{m:02d}' if m else None
        venc=re.search(r'MES DE VENCIMIENTO DE LAS EXPENSAS:\s*(\w+)\s+(20\d\d)',text,re.I)
        if venc:
            m=normalize_month(venc.group(1))
            if m:
                d=dt.date(int(venc.group(2)),m,1)-dt.timedelta(days=1)
                return d.strftime('%Y-%m')
    return None


def formatted(month):
    y,m=map(int,month.split('-'))
    return {'id':month,'label':f'{MONTHS[m-1]} {y}','monthShort':SHORT[m-1]}


def extract_debtors_lagos(txt):
    tail=txt.rsplit('Deudores:',1)[-1] if 'Deudores:' in txt else ''
    res=[]
    pat=re.compile(r'(?<![A-Za-z0-9])(?P<unit>CH[-.]?\d{2}|\d{2}[.\-]\d{2})\s+[^$\n]{0,60}\$\s*(?P<amount>\d[\d.,]+)')
    for m in pat.finditer(tail):
        unit=m.group('unit').replace('.','-')
        val=amt(m.group('amount'))
        if val is not None:res.append({'unit':unit,'amount':val})
    return res


def extract_debtors_alem(txt):
    tail=txt.split('Listado de morosos',1)[-1].split('Datos de juicios',1)[0] if 'Listado de morosos' in txt else ''
    tail=re.split(r'\bTOTAL\s*:\s*\$?',tail,maxsplit=1,flags=re.I)[0]
    p=re.compile(r'(?<![\w-])(?P<unit>A\d{1,2}|\d{2}-\d{2})\s*\[\d{3}\]')
    ms=list(p.finditer(tail)); rows=[]
    for i,m in enumerate(ms):
        seg=tail[m.end():(ms[i+1].start() if i+1<len(ms) else len(tail))]
        found=MONEY.findall(seg)
        if found:rows.append({'unit':m.group('unit'),'amount':amt(found[-1])})
    return rows


def extract_lagos(pages, period_override=None):
    txt='\n'.join(pages)
    lines=pages[0].splitlines()
    blocks=[]; provider_rows=[]; notes=[]; current=None
    for line in lines:
        t=line.strip()
        h=re.match(r'^(0[1-9])-\s*([A-ZÁÉÍÓÚÑ][A-ZÁÉÍÓÚÑ \-]+?)\s+TOTAL RUBRO\s*[-–]*\s*>',t)
        if h:
            cat=h.group(2).title().replace('E Impuestos','e impuestos')
            current=cat
            blocks.append({'category':cat,'amount':parse_last(t),'type':'No habitual' if h.group(1)=='08' else 'Rubros 01-04'})
            continue
        if t.startswith('Total computable para determinar las expensas del mes:'):
            total=parse_last(t)
            break
        if current is None or not t or t.startswith('----') or 'Participación' in t:continue
        if not MONEY.search(t):continue
        if t.startswith('TOTAL RUBRO'):continue
        # El último número del renglón es el importe de la partida; importes incluidos en la descripción requieren cotejo.
        val=parse_last(t)
        if val is None:continue
        # Separar razón social antes del tipo EMP / Gasto N.H / etc.; no transferir datos de titulares.
        name=t.split('-EMP ',1)[0].split('-EMP.',1)[0].split('-Gasto N.H',1)[0].split('-Fondo de reserva',1)[0].strip()
        name=re.sub(r'\s{2,}.*$','',name).strip(' -')
        if not name or name.startswith('0'):continue
        detail=t[len(name):].strip()
        provider_rows.append({'provider':name.title(),'category':current,'detail':detail[:240],'amount':val,'type':'No habitual' if current.lower().startswith('no habitual') else 'Ordinario habitual'})
    else:
        total=None
    debt=extract_debtors_lagos(txt)
    nonhabit=sum((cents(x['amount']) for x in blocks if x['type']=='No habitual'),Decimal('0'))
    funds_op=sum((cents(x['amount']) for x in provider_rows if 'FONDO OPERATIVO' in x['provider'].upper()),Decimal('0'))
    funds_res=sum((cents(x['amount']) for x in provider_rows if 'FONDO DE RESERVA' in x['provider'].upper()),Decimal('0'))
    mo=re.search(r'Su participación en la presente liquidación:\s*\$\s*([\d.,]+)',txt,re.I)
    d={**formatted(period_override or detect_period(txt,'lagos-2797')),
      'liquidatedTotal':total,'habitualExpenses':amt(cents(total)-nonhabit) if total is not None else None,
      'nonHabitualExpenses':float(nonhabit),'fundOperating':float(funds_op),'fundReserve':float(funds_res),
      'unitCharge':amt(mo.group(1)) if mo else None,
      'debtors':debt,'listedDebtTotal':float(sum((cents(x['amount']) for x in debt),Decimal('0'))),
      'composition':blocks,'providers':provider_rows,
      'notes':'Carga asistida v1.4. Revisar gastos no habituales y provisiones antes de publicar.',
      'observations':notes,
      'cashFinal':None,'netCash':None,'accountsPayable':None,'debtRecovered':None,'interestReceivable':None,
      'interestCollected':None,'ordinaryExpenses':None,'extraordinaryExpenses':None,'pdf':None,'report':None,
      'source':{'name':'Original privado no publicado','page':1,'scope':'Liquidación individual; no equivale a balance ni informa caja.'}}
    return d


AL_CATS={'SERVICIOS PÚBLICOS':'Servicios públicos','ABONO DE SERVICIOS':'Abono de servicios',
 'MANTENIMIENTO DE PARTES COMUNES':'Mantenimiento ordinario','GASTOS BANCARIOS':'Gastos bancarios',
 'GASTOS DE LIMPIEZA':'Limpieza','GASTOS DE ADMINISTRACIÓN':'Administración','SEGUROS ORDINARIOS':'Seguros',
 'ASCENSORES':'Ascensores','SEGURIDAD':'Seguridad',
 'GASTOS ORDINARIOS NO HABITUALES':'Gastos ordinarios no habituales',
 'MANTENIMIENTO DE PARTES COMUNES NO HABITUALES':'Gastos ordinarios no habituales',
 'MANTENIMIENTO Y REPARACIONES EXTRAORDINARIAS':'Mantenimiento extraordinario'}


def get_after_currency(text,pattern):
    m=re.search(pattern + r'[^\n]{0,140}?\$\s*(-?\s*[\d.,]+)',text,re.I)
    return amt(m.group(1)) if m else None


def extract_alem(pages, period_override=None):
    txt='\n'.join(pages)
    period=period_override or detect_period(txt,'alem-1274')
    if not period:raise ValueError('No se identificó el mes de cierre de Alem. Usá --mes.')
    d={**formatted(period)}
    d['ordinaryExpenses']=get_after_currency(txt,r'TOTAL GASTOS ORDINARIOS\s*\([^)]*\)')
    d['extraordinaryExpenses']=get_after_currency(txt,r'TOTAL GASTOS EXTRAORDINARIOS\s*\([^)]*\)')
    d['totalExpenses']=get_after_currency(txt,r'TOTAL GASTOS\s*:')
    for k,v in {'cashStart':r'Saldo anterior\s*\[en Pesos\]', 'cashFinal':r'Saldo al cierre\s*\[en Pesos\]',
            'paidCurrent':r'Ingresos por pago de expensas en t[eé]rmino',
            'lateFeesCollected':r'Ingresos por recargos por pagos al 2[oº]\s*vto',
            'debtRecovered':r'Ingresos por pago de expensas adeudadas',
            'interestCollected':r'Ingresos por pago de intereses',
            'otherIncome':r'Ingresos extraordinarios: otros',
            'debtCapital':r'Cuentas a Cobrar\s*-\s*Deudas',
            'interestReceivable':r'Cuentas a Cobrar\s*-\s*Intereses',
            'currentReceivables':r'Cuentas a Cobrar\s*-\s*Expensas',
            'unidentifiedCollections':r'Cobranzas No Identificadas',
            'accountsPayable':r'Cuentas por Pagar\s*\$?'} .items():
        d[k]=get_after_currency(txt,v)
    # cuentas por pagar: en cuadro de estado patrimonial la cifra aparece en misma línea a continuación.
    d['netCash']=amt(cents(d['cashFinal'])-cents(d['accountsPayable'])) if d.get('cashFinal') is not None and d.get('accountsPayable') is not None else None
    d['particularExpenses']=0
    d['debtors']=extract_debtors_alem(txt)
    comps=[];provs=[]; current=None;kind='Ordinario'; prev_vendor=''
    for pg in pages[:2]:
        for line in pg.splitlines():
            t=line.strip()
            if t.startswith('GASTOS EXTRAORDINARIOS DEL PERÍODO'):kind='Extraordinario';current=None;continue
            if t.startswith('GASTOS DEVENGADOS PENDIENTES DE PAGO'):break
            # Headings may have multiple columns on same line; avoid overmatching by prefix.
            u=t.upper()
            candidate=next((v for k,v in AL_CATS.items() if u.startswith(k+' ') or u==k),None)
            if candidate and 'GASTOS GENERAL' in u:current=candidate;continue
            if 'Total rubro' in t and current:
                val=parse_last(t)
                if val is not None:comps.append({'category':current,'amount':val,'type':kind})
                continue
            if not t or t.startswith('SUBTOTALES') or 'TOTAL GASTOS' in u or 'GASTOS GENERAL' in u:continue
            if '$' not in t and not MONEY.search(t) and '[' not in t and current and len(t)<110 and re.search(r'[A-ZÁÉÍÓÚÑ]{3}',t) and not t.startswith('GASTOS'):
                prev_vendor=t
                continue
            mo=EUR.findall(t)
            if not mo:continue
            if not current:continue
            val=amt(mo[-1])
            before=t[:t.index('$')].strip()
            name=re.split(r'\s{2,}|\[Fc\.|\[Tk\.|\[Pago',before,maxsplit=1)[0].strip()
            if not name or name.startswith('['):name=prev_vendor
            name=re.sub(r'\s*\[CU(?:IT|IL).*','',name).strip()
            if not name or name.upper().startswith(('TOTAL','SUBTOTAL')):continue
            provs.append({'provider':name,'category':current,'detail':before[-170:], 'amount':val,'type':kind})
    d['composition']=comps;d['providers']=provs
    d['notes']='Carga asistida v1.4. Cotejar manualmente partidas, pagos y saldos antes de aprobar.'
    d['pdf']=None;d['report']=None
    return d


def check_draft(record,building):
    m=record['month']; issues=[]; warnings=[]
    top = 'totalExpenses' if building=='alem-1274' else 'liquidatedTotal'
    total=m.get(top)
    if total is None:issues.append('Falta total principal de la liquidación.')
    for key in ('composition','providers','debtors'):
        if not isinstance(m.get(key),list) or not m[key]:issues.append('Falta lista: '+key)
    def compare(label,v1,v2):
        if v1 is None or v2 is None:issues.append('No se puede conciliar '+label);return
        if abs(cents(v1)-cents(v2))>TOL:issues.append(label+f': {v1} ≠ {v2}')
    if total is not None:
        compare('rubros / total',total,sum((cents(c['amount']) for c in m.get('composition',[])),Decimal('0')))
        compare('proveedores / total',total,sum((cents(c['amount']) for c in m.get('providers',[])),Decimal('0')))
        if building=='alem-1274':
            a=m.get('ordinaryExpenses');b=m.get('extraordinaryExpenses')
            if a is not None and b is not None:compare('ordinarios + extraordinarios',total,cents(a)+cents(b)+cents(m.get('particularExpenses') or 0))
            else:issues.append('Faltan ordinarios o extraordinarios.')
        else:
            a=m.get('habitualExpenses');b=m.get('nonHabitualExpenses')
            if a is not None and b is not None:compare('habituales + no habituales',total,cents(a)+cents(b))
            else:issues.append('Faltan habituales o no habituales.')
    debtkey='debtCapital' if building=='alem-1274' else 'listedDebtTotal'
    if m.get(debtkey) is None:issues.append('Deuda total no informada: '+debtkey)
    else:compare('deuda / suma de unidades',m[debtkey],sum((cents(c['amount']) for c in m.get('debtors',[])),Decimal('0')))
    units=[d.get('unit') for d in m.get('debtors',[])]
    if len(set(units))!=len(units):issues.append('Unidades deudoras repetidas.')
    if any(not str(x.get('provider','')).strip() for x in m.get('providers',[])):issues.append('Proveedores sin identificar.')
    if not re.fullmatch(r'20\d\d-(0[1-9]|1[0-2])',str(m.get('id',''))):issues.append('Mes YYYY-MM inválido.')
    for key in ('cashFinal','accountsPayable','debtRecovered'):
        if building=='lagos-2797' and m.get(key) is not None:warnings.append(f'Lagos {key} no suele surgir de la liquidación individual; comprobar origen.')
    return {'blocking':issues,'warnings':warnings,'ready':not issues}


def arsmoney(value):
    s=f'{float(value):,.2f}'
    return '$ '+s.replace(',','@').replace('.',',').replace('@','.')


def public_report(repo,building,month,record,destination):
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.platypus import SimpleDocTemplate,Paragraph,Spacer,Table,TableStyle,KeepTogether
        from reportlab.lib import colors
    except ImportError as exc:raise RuntimeError('Instalá dependencias: python -m pip install -r scripts/requirements_carga_v14.txt') from exc
    m=record['month'];sty=getSampleStyleSheet()
    sty.add(ParagraphStyle(name='SectionV14',parent=sty['Heading2'],fontSize=11,spaceBefore=10,spaceAfter=5))
    doc=SimpleDocTemplate(str(destination),pagesize=A4,rightMargin=45,leftMargin=45,topMargin=45,bottomMargin=45)
    content=[Paragraph('Informe mensual de expensas — '+('Alem 1274' if building=='alem-1274' else 'Torre VI · Ovidio Lagos 2797'),sty['Title']),
             Paragraph(html.escape(m['label'])+' · Documento derivado, validado manualmente',sty['Normal']),Spacer(1,15)]
    total=m.get('totalExpenses') if building=='alem-1274' else m.get('liquidatedTotal')
    debt=m.get('debtCapital') if building=='alem-1274' else m.get('listedDebtTotal')
    rows=[['Indicador','Valor'],['Total informado',arsmoney(total)],['Deuda visible',arsmoney(debt)],['Unidades deudoras',str(len(m.get('debtors',[])))]]
    if building=='alem-1274':
        for name,k in [('Gasto ordinario','ordinaryExpenses'),('Gasto extraordinario','extraordinaryExpenses'),('Caja final','cashFinal'),('Cuentas por pagar','accountsPayable')]:
            if m.get(k) is not None:rows.append([name,arsmoney(m[k])])
    else:
        rows.append(['No habitual liquidado',arsmoney(m['nonHabitualExpenses'])])
    tbl=Table(rows,colWidths=[280,200]);tbl.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#e9eef2')),('GRID',(0,0),(-1,-1),.3,colors.HexColor('#c7d0d8')),('PADDING',(0,0),(-1,-1),7)]));content.append(tbl)
    for title,key,label in [('Composición de la liquidación','composition','category'),('Movimientos por proveedor (mayores importes)','providers','provider'),('Unidades deudoras (sin nombres)','debtors','unit')]:
        content.append(Paragraph(title,sty['SectionV14']))
        item=sorted(m.get(key,[]),key=lambda x:abs(x.get('amount',0)),reverse=True)
        rows=[[('Rubro' if key=='composition' else 'Proveedor' if key=='providers' else 'Unidad'),'Monto']]+[[str(x.get(label,''))[:55],arsmoney(x['amount'])] for x in item[:20]]
        tb=Table(rows,colWidths=[340,140],repeatRows=1,hAlign='LEFT');tb.setStyle(TableStyle([('GRID',(0,0),(-1,-1),.25,colors.lightgrey),('BACKGROUND',(0,0),(-1,0),colors.HexColor('#e9eef2')),('VALIGN',(0,0),(-1,-1),'TOP'),('LEFTPADDING',(0,0),(-1,-1),7),('BOTTOMPADDING',(0,0),(-1,-1),5)]));content.append(tb)
    content.extend([Spacer(1,16),Paragraph('<b>Alcance:</b> importe liquidado no equivale necesariamente a egreso pagado. Saldos de deuda publicados no acreditan por sí mismos pagos, convenios o recuperos. Datos extraídos y revisados contra el PDF aportado; no representa auditoría bancaria.',sty['BodyText']),
                    Spacer(1,8),Paragraph('Sólo se consignan unidades funcionales, sin nombres de titulares. El PDF original con datos personales permanece fuera del sitio publicado.',sty['BodyText'])])
    doc.build(content)


def prepare(args):
    pdf=Path(args.pdf).expanduser().resolve()
    if not pdf.is_file():raise FileNotFoundError(pdf)
    pages=read_pdf(pdf);txt='\n'.join(pages)
    building=detect_building(txt)
    if args.edificio and building != args.edificio:raise ValueError('El edificio elegido no coincide con el identificado en el PDF; se detuvo para evitar mezcla.')
    month=detect_period(txt,building)
    if args.mes and month and args.mes != month:raise ValueError(f'El mes manual {args.mes} difiere del mes detectado {month}. Revisá la fuente.')
    month=args.mes or month
    if not month:raise ValueError('No se pudo identificar el mes; usar --mes y revisar el PDF.')
    proposal=extract_alem(pages,month) if building=='alem-1274' else extract_lagos(pages,month)
    if proposal['id']!=month:raise ValueError('Inconsistencia de mes detectado.')
    destination=(Path(args.salida).expanduser().resolve() if args.salida else Path.cwd().resolve().parent/'consorcios_cargas_privadas')/(building+'_'+month)
    if destination.exists():raise FileExistsError(f'Ya existe esta revisión: {destination}. Usá otra --salida o archivá la anterior; no se sobrescribe.')
    destination.mkdir(parents=True)
    record={'formato':'carga_mensual_v14','estado':'PENDIENTE_DE_REVISION','edificio':building,'mes':month,
            'archivoOriginal':str(pdf),'sha256Original':sha(pdf),'paginas':len(pages),
            'fechaExtraccion':dt.datetime.now(dt.timezone.utc).isoformat(),
            'advertencia':'Los montos son candidatos extraídos automáticamente. Ningún PDF original se publica.',
            'revision':{'aprobado':False,'observaciones':'','responsable':'','cotejoPDF':False},
            'month':proposal}
    validation=check_draft(record,building)
    (destination/'borrador.json').write_text(json.dumps(record,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    (destination/'control.json').write_text(json.dumps(validation,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    make_preview(destination,record,validation)
    print('Borrador privado:', destination/'borrador.json')
    print('Vista de revisión:',destination/'revision.html')
    print('Bloqueos:',len(validation['blocking']));[print(' -',x) for x in validation['blocking']]
    print('No se modificó ni publicó ningún archivo del dashboard.')


def make_preview(destination,record,validation):
    raw=json.dumps(record,ensure_ascii=False,indent=2).replace('</','<\\/')
    initial=json.dumps(validation,ensure_ascii=False)
    htmlpage='''<!doctype html><html lang="es"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Revisión privada de expensas v1.4</title>
<style>body{font:16px system-ui,sans-serif;margin:0;background:#f6f8fa;color:#1d2835}main{max-width:1100px;margin:auto;padding:18px}.panel{background:white;border:1px solid #d6dee7;padding:18px;border-radius:12px;margin-bottom:14px}textarea{width:100%;box-sizing:border-box;font:13px Consolas,monospace;height:55vh;padding:12px}button{padding:11px 16px;margin:5px;background:#24456a;color:white;border:0;border-radius:7px}#results li{margin-bottom:7px}.alert{border-left:4px solid #b37421;padding:10px;background:#fff4e5}.ok{border-left-color:#277b60;background:#e8f5ec}code{background:#f0f3f6;padding:2px}</style>
<main><h1>Revisión local de expensas · v1.4</h1><p class="alert"><b>Documento privado.</b> No publiques esta página ni el borrador en GitHub. El programa no sube el PDF y no publica datos sin revisión.</p>
<div class="panel"><h2>Pasos</h2><p>1. Compará con el PDF <b>cada importe</b>, la composición, las partidas de proveedores y las deudas por unidad. 2. Editá el JSON. 3. Marcá <code>revision.aprobado=true</code> y <code>revision.cotejoPDF=true</code>, escribiendo responsable y observaciones. 4. Usá "Validar" y "Descargar revision_aprobada.json". 5. Ejecutá el comando publicar (ver manual).</p><p><b>Con carácter excluyente:</b> si faltan partidas, corregilas; un cero no reemplaza un dato faltante.</p></div>
<div class="panel"><h2>Control preliminar</h2><ul id="results"></ul><button type="button" onclick="validate()">Validar JSON</button><button type="button" onclick="download()">Descargar revisión editada</button><p id="out"></p></div>
<div class="panel"><h2>Datos extraídos para revisar</h2><textarea id="editor" spellcheck="false"></textarea></div></main>
<script>const initial=INITIAL_JSON;document.getElementById('editor').value=RAW_JSON;
function validate(){let r=[];let d;try{d=JSON.parse(document.getElementById('editor').value)}catch(e){r=['JSON inválido: '+e.message];show(r);return false}let m=d.month||{};let sum=k=>(m[k]||[]).reduce((s,x)=>s+Number(x.amount||0),0);let total=Number(m[d.edificio==='alem-1274'?'totalExpenses':'liquidatedTotal']);if(Math.abs(total-sum('composition'))>.03)r.push('Rubros no concilian con total.');if(Math.abs(total-sum('providers'))>.03)r.push('Proveedores no concilian con total.');let deuda=Number(m[d.edificio==='alem-1274'?'debtCapital':'listedDebtTotal']);if(Math.abs(deuda-sum('debtors'))>.03)r.push('Unidades no concilian con deuda.');if(!d.revision||!d.revision.aprobado||!d.revision.cotejoPDF||!d.revision.responsable)r.push('Falta aprobación y cotejo documental.');show(r.length?r:['Control preliminar OK. La revisión definitiva la ejecuta el script al publicar.']);return r.length===0}
function show(r){document.getElementById('results').replaceChildren(...r.map(x=>{let li=document.createElement('li');li.textContent=x;return li}))}function download(){let t=document.getElementById('editor').value;try{JSON.parse(t)}catch(e){alert('JSON inválido: '+e.message);return}let a=document.createElement('a'),b=new Blob([t],{type:'application/json'});a.href=URL.createObjectURL(b);a.download='revision_aprobada.json';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000)}show(initial.blocking.length?initial.blocking:['Sin diferencias numéricas preliminares. Igual se requiere cotejo con PDF.']);</script></html>'''
    htmlpage=htmlpage.replace('INITIAL_JSON',initial).replace('RAW_JSON',json.dumps(raw,ensure_ascii=False))
    (destination/'revision.html').write_text(htmlpage,encoding='utf-8')


def publish(args):
    repo=Path(args.repo).expanduser().resolve()
    inputpath=Path(args.revision).expanduser().resolve()
    rec=json.loads(inputpath.read_text(encoding='utf-8'))
    if rec.get('formato')!='carga_mensual_v14':raise ValueError('No es un borrador v1.4.')
    review=rec.get('revision') or {}
    if not (review.get('aprobado') is True and review.get('cotejoPDF') is True and str(review.get('responsable','')).strip() and str(review.get('observaciones','')).strip()):
        raise ValueError('No consta revisión humana, cotejo con PDF, responsable y observaciones.')
    src=Path(rec.get('archivoOriginal',''))
    if not src.is_file() or sha(src)!=rec.get('sha256Original'):raise ValueError('PDF original no disponible o cambió: la publicación queda bloqueada.')
    if detect_building('\n'.join(read_pdf(src)))!=rec['edificio']:raise ValueError('El origen no corresponde al edificio de la revisión.')
    period=detect_period('\n'.join(read_pdf(src)),rec['edificio'])
    if period and period != rec['mes']:raise ValueError('Mes de revisión no coincide con PDF original.')
    if rec['month']['id']!=rec['mes']:raise ValueError('Mes inconsistente en el borrador.')
    state=check_draft(rec,rec['edificio'])
    if state['blocking']:raise ValueError('No se puede publicar. Controles pendientes:\n- '+'\n- '.join(state['blocking']))
    rel=('data/expensas-2026.json' if rec['edificio']=='alem-1274' else f'consorcios/lagos-2797/data/{rec["mes"][:4]}.json')
    path=repo/rel
    if not path.is_file():raise FileNotFoundError(f'No se encontró el archivo destino en el proyecto: {rel}')
    data=json.loads(path.read_text(encoding='utf-8'))
    if any(x.get('id')==rec['mes'] for x in data.get('months',[])):raise ValueError('Ese edificio/mes ya existe; no se reemplazan meses automáticamente.')
    # Prever salida e informe sin usar datos confidenciales.
    report_rel=(f'informes/{rec["mes"].replace("-","")}-informe.pdf' if rec['edificio']=='alem-1274' else f'consorcios/lagos-2797/informes/{rec["mes"].replace("-","")}-informe.pdf')
    if (repo/report_rel).exists():raise FileExistsError(f'El informe ya existe: {report_rel}')
    m=copy.deepcopy(rec['month']);m['pdf']=None;m['report']=report_rel
    m['debtors']=[{'unit':str(x['unit']).strip(),'amount':amt(x['amount'])} for x in m['debtors']]
    if any(not re.fullmatch(r'(?:A\d{1,2}|CH-\d{2}|\d{2}-\d{2})',x['unit']) for x in m['debtors']):
        raise ValueError('Las unidades deben ser códigos funcionales, sin nombres de titulares.')
    if rec['edificio']=='lagos-2797':m['source']={'name':'PDF original privado verificado por operador','page':1,'scope':'Liquidación individual con listado de deuda. Sin cuadro de caja.'}
    # Evitar incorporar rutas locales, nombres de consorcistas o datos de contacto.
    for key in ('archivoOriginal','sha256Original','revision','titular','owner'):
        m.pop(key,None)
    m['notes']=str(m.get('notes',''))[:600]
    new=copy.deepcopy(data)
    new['months'].append(m)
    new['months'].sort(key=lambda x:x['id'])
    new['meta']['lastLoadedMonth']=max(x['id'] for x in new['months'])
    final_json=json.dumps(new,ensure_ascii=False,indent=2)+'\n'
    # Validación de código fuente antes de modificar el repo: simulación auditor v1.3 con copia temporal del dataset.
    import tempfile
    with tempfile.TemporaryDirectory(prefix='consorcios_v14_') as tmp:
        test=Path(tmp)/'repo'
        for relpath in ('data/expensas-2026.json','consorcios/lagos-2797/data/2025.json','consorcios/lagos-2797/data/2026.json','data/seguimiento_fondos_v12.json'):
            f=repo/relpath
            if f.is_file():
                x=test/relpath;x.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(f,x)
        target=test/rel;target.parent.mkdir(parents=True,exist_ok=True);target.write_text(final_json,encoding='utf-8')
        # Auditar solo consistencia aritmética con el v1.3 sin exigir documentos todavía no generados.
        import importlib.util
        ap=repo/'scripts/auditar_consorcios_v13.py'
        if ap.is_file():
            spec=importlib.util.spec_from_file_location('auditor_13',ap);mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)
            result=mod.audit(test)
            found=[x for x in result['months'] if x['building']==rec['edificio'] and x['id']==rec['mes']]
            errors=[x for x in found[0]['checks'] if x['state']=='error'] if found else [{'detail':'No figura en auditoría'}]
            if errors:raise ValueError('Auditor v1.3 detectó problemas: '+' / '.join(x['detail'] for x in errors))
    # Crear informe primero en carpeta privada, validar y luego pasar archivos a repo.
    import tempfile
    with tempfile.TemporaryDirectory(prefix='consorcios_report_v14_') as tmp:
        tmpreport=Path(tmp)/'informe.pdf';public_report(repo,rec['edificio'],rec['mes'],rec,tmpreport)
        if not tmpreport.is_file() or tmpreport.stat().st_size<1500:raise RuntimeError('No se generó un informe válido.')
        if args.simular:
            print('SIMULACIÓN OK. Mes:',rec['mes'],'destino:',rel,'informe:',report_rel)
            return
        reportdest=repo/report_rel;reportdest.parent.mkdir(parents=True,exist_ok=True)
        backup=repo.parent/(repo.name+'_respaldo_v14_'+dt.datetime.now().strftime('%Y%m%d_%H%M%S'))
        (backup/path.relative_to(repo)).parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(path,backup/path.relative_to(repo))
        tmpjson=path.with_suffix('.json.tmp_v14')
        try:
            shutil.copy2(tmpreport,reportdest)
            tmpjson.write_text(final_json,encoding='utf-8')
            tmpjson.replace(path)
            audit=repo/'scripts/auditar_consorcios_v13.py'
            if audit.is_file():
                r=subprocess.run([sys.executable,str(audit),'--build','--root',str(repo)],capture_output=True,text=True)
                if r.returncode:raise RuntimeError('Falló regeneración v1.3: '+r.stderr)
        except Exception:
            shutil.copy2(backup/path.relative_to(repo),path)
            if reportdest.is_file():reportdest.unlink()
            if tmpjson.is_file():tmpjson.unlink()
            raise
        print('PUBLICADO LOCALMENTE (sin git push):',rec['mes'],rec['edificio'])
        print('JSON:',rel,'\nInforme derivado:',report_rel,'\nRespaldo:',backup)
        print('Original privado fuera del repo:',src)
        print('Revisá localhost y git diff antes de commit/push.')


def main():
    p=argparse.ArgumentParser(description='Carga mensual semiautomática para Dashboard Consorcios')
    sub=p.add_subparsers(dest='command',required=True)
    a=sub.add_parser('preparar',help='extraer borrador y revisión HTML, sin tocar dashboard')
    a.add_argument('--pdf',required=True);a.add_argument('--salida',help='Carpeta padre privada, fuera del repositorio');a.add_argument('--mes',help='YYYY-MM sólo si no se detecta');a.add_argument('--edificio',choices=['alem-1274','lagos-2797'])
    b=sub.add_parser('validar',help='comprobar borrador editado');b.add_argument('--revision',required=True)
    c=sub.add_parser('publicar',help='aplicar revisión aprobada, generar informe y regenerar auditoría');c.add_argument('--revision',required=True);c.add_argument('--repo',required=True);c.add_argument('--simular',action='store_true')
    args=p.parse_args()
    try:
        if args.command=='preparar':prepare(args)
        elif args.command=='publicar':publish(args)
        else:
            rec=json.loads(Path(args.revision).read_text(encoding='utf8'));q=check_draft(rec,rec['edificio'])
            print(json.dumps(q,ensure_ascii=False,indent=2));sys.exit(0 if q['ready'] else 1)
    except Exception as exc:print('ERROR:',str(exc),file=sys.stderr);sys.exit(1)

if __name__=='__main__':main()
