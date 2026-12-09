"""Strict portable portfolio data and deterministic, local-only source exports."""
from __future__ import annotations

import hashlib
import io
import json
import re
import unicodedata
import uuid
import zipfile

if __package__:
    from .page_design import FIELDS as DESIGN_FIELDS, validate_node, DESIGN_JS, DESIGN_CSS
else:
    import importlib.util
    from pathlib import Path
    _design_spec = importlib.util.spec_from_file_location('page_design', Path(__file__).with_name('page_design.py'))
    _design = importlib.util.module_from_spec(_design_spec)
    _design_spec.loader.exec_module(_design)
    DESIGN_FIELDS, validate_node = _design.FIELDS, _design.validate_node
    DESIGN_JS, DESIGN_CSS = _design.DESIGN_JS, _design.DESIGN_CSS

MAX_DOCUMENT_BYTES = 512 * 1024
MAX_PREVIEW_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_BYTES = 80 * 1024 * 1024
_URL = re.compile(r'(?:[a-z][a-z0-9+.-]*://|\b(?:https?|ftp|file|data|javascript):|\bwww\.)', re.I)
_URL_KEYWORD = re.compile(r'(?:\b(?:https?|ftp|file|data|javascript):|\bwww\.)', re.I)
_ASCII_CTRL = re.compile(r'[\x00-\x09\x0b-\x1f\x7f]')
_SCHEME_CHARS = frozenset('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+.-')
_ASCII_ALPHA = frozenset('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ')
_HEX = re.compile(r'[0-9a-f]{64}')
_EMAIL = re.compile(r'[A-Za-z0-9]+(?:[._+-][A-Za-z0-9]+)*@[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*(?:\.[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*)+')


def _has_url(value: str) -> bool:
    if (':' in value or '.' in value) and _URL_KEYWORD.search(value):
        return True
    pos = value.find('://')
    while pos != -1:
        i = pos - 1
        while i >= 0 and value[i] in _SCHEME_CHARS:
            if value[i] in _ASCII_ALPHA:
                return True
            i -= 1
        pos = value.find('://', pos + 3)
    return False


def _has_disallowed_control(value: str) -> bool:
    if value.isascii():
        return _ASCII_CTRL.search(value) is not None
    return any(c != '\n' and unicodedata.category(c) in ('Cc', 'Cf', 'Cs') for c in value)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def exact(value, keys, optional=()):
    if type(value) is not dict or set(value) - set(optional) != set(keys.split()):
        raise ValueError('Unsupported portfolio fields')


def text(value, minimum, maximum):
    if (type(value) is not str or not minimum <= len(value) <= maximum
            or (minimum and not value.strip())
            or _has_disallowed_control(value)
            or '<' in value or '>' in value or _has_url(value)):
        raise ValueError(f'Use plain text of {minimum} to {maximum} characters')


def items(value, minimum, maximum):
    if type(value) is not list or not minimum <= len(value) <= maximum:
        raise ValueError('Invalid portfolio item count')


def validate_document(document):
    exact(document, 'schema name headline introduction about contact resume categories theme', ('galleryLayout', *DESIGN_FIELDS['portfolio']))
    validate_node(document, 'portfolio')
    if 'galleryLayout' in document and (type(document['galleryLayout']) is not str or document['galleryLayout'] not in ('grid', 'single')):
        raise ValueError('Unsupported photo layout')
    if document['schema'] != 'leaf.portfolio.v1' or document['theme'] != 'light':
        raise ValueError('Unsupported portfolio schema or theme')
    for key, low, high in [('name', 1, 120), ('headline', 1, 240), ('introduction', 0, 2400), ('about', 0, 8000)]:
        text(document[key], low, high)
    contact = document['contact']
    exact(contact, 'email location')
    email = contact['email']
    if type(email) is not str or len(email) > 254 or (email and not _EMAIL.fullmatch(email)):
        raise ValueError('Use a valid contact email or leave it empty')
    text(contact['location'], 0, 160)
    items(document['resume'], 0, 8)
    for section in document['resume']:
        exact(section, 'heading entries', DESIGN_FIELDS['section'])
        validate_node(section, 'section')
        text(section['heading'], 1, 120)
        items(section['entries'], 0, 20)
        for entry in section['entries']:
            exact(entry, 'title subtitle dates description', DESIGN_FIELDS['entry'])
            validate_node(entry, 'entry')
            for key, high in [('title', 200), ('subtitle', 240), ('dates', 120), ('description', 2400)]:
                text(entry[key], 0, high)
    items(document['categories'], 1, 12)
    slugs, total = set(), 0
    references = {}
    for category in document['categories']:
        exact(category, 'slug title description hero images', DESIGN_FIELDS['category'])
        validate_node(category, 'category')
        slug = category['slug']
        if (type(slug) is not str or not re.fullmatch(r'[a-z][a-z0-9-]{0,47}', slug)
                or slug in slugs or slug in {'about', 'resume', 'home'}):
            raise ValueError('Use unique category slugs, excluding home, about and resume')
        slugs.add(slug)
        text(category['title'], 1, 120)
        text(category['description'], 0, 1200)
        items(category['images'], 0, 200)
        total += len(category['images'])
        if total > 200 or type(category['hero']) is not int or not (0 <= category['hero'] < len(category['images']) if category['images'] else category['hero'] == 0):
            raise ValueError('Invalid hero or more than 200 images')
        seen = set()
        for image in category['images']:
            exact(image, 'material_id sha256 preview_sha256 title alt', DESIGN_FIELDS['image'])
            validate_node(image, 'image')
            mid = image['material_id']
            try:
                valid = type(mid) is str and str(uuid.UUID(mid)) == mid
            except (ValueError, AttributeError):
                valid = False
            if not valid or mid in seen:
                raise ValueError('Invalid or duplicate photo reference')
            seen.add(mid)
            for key in ('sha256', 'preview_sha256'):
                if type(image[key]) is not str or not _HEX.fullmatch(image[key]):
                    raise ValueError('Invalid photo digest')
            pair = (image['sha256'], image['preview_sha256'])
            if mid in references and references[mid] != pair:
                raise ValueError('Conflicting photo digests')
            references[mid] = pair
            text(image['title'], 0, 200)
            text(image['alt'], 1, 400)
    raw = canonical(document)
    if len(raw) > MAX_DOCUMENT_BYTES:
        raise ValueError('Portfolio exceeds 512 KiB')
    return json.loads(raw)


def image_references(document):
    return {image['material_id']: image for category in document['categories'] for image in category['images']}


PORTFOLIO_CSS = """*{box-sizing:border-box}body{margin:0}.portfolio{background:white;color:#202020;font:16px/1.6 Arial,sans-serif;min-height:100%;padding:clamp(20px,4vw,64px);overflow-wrap:anywhere}.portfolio nav{display:flex;flex-wrap:wrap;gap:12px 24px;margin-bottom:48px}.portfolio button,.portfolio a{color:inherit;font:inherit}.portfolio nav button{background:none;border:0;padding:4px;cursor:pointer}.portfolio h1{font:400 clamp(32px,5vw,64px)/1.15 Georgia,serif}.portfolio p{white-space:pre-wrap;max-width:70ch}.portfolio-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:32px}.portfolio-grid button,.portfolio-grid a{display:block;min-width:0;background:none;border:0;text-align:left;padding:0;text-decoration:none;cursor:pointer}.portfolio img{display:block;width:100%;height:auto;max-height:75vh;object-fit:contain}.portfolio figure{margin:0;min-width:0}.portfolio-viewer{position:fixed;inset:0;z-index:200;background:white;overflow:auto;padding:24px}.portfolio-viewer img{max-height:80vh}.portfolio-viewer button{margin-bottom:16px}.portfolio :focus-visible{outline:2px solid #202020;outline-offset:4px}@media(max-width:600px){.portfolio-grid{grid-template-columns:minmax(0,1fr)}.portfolio nav{margin-bottom:24px}}
.portfolio-viewer{scroll-padding-block-start:5em}.portfolio-viewer>button:first-child{position:sticky;top:0;z-index:1}.portfolio-viewer[data-visual-zoom]>button:first-child{line-height:1.15}
.portfolio-viewer:has(> [role="status"]:focus-within){scroll-padding-block:6px}
.portfolio-viewer:has(> [role="status"]:focus-within)>button:first-child{position:static}
"""

_VIEWER = """'use client';
import {useEffect,useRef,useState} from 'react';
export default function Gallery({images,galleryLayout}) {
 const [selected,setSelected]=useState(null); const trigger=useRef(null); const closeButton=useRef(null);
 const close=()=>{setSelected(null);trigger.current?.focus();};
 useEffect(()=>{if(!selected)return;closeButton.current?.focus();const key=e=>{if(e.key==='Escape')close();if(e.key==='Tab'){e.preventDefault();closeButton.current?.focus();}};window.addEventListener('keydown',key);return()=>window.removeEventListener('keydown',key);},[selected]);
 return <><div className="portfolio-grid" data-gallery-layout={galleryLayout || 'grid'}>{images.map((image,i)=><figure key={image.material_id}><button onClick={e=>{trigger.current=e.currentTarget;setSelected(image);}}><img loading="lazy" src={'/images/'+image.material_id+'.jpg'} alt={image.alt}/><span>{image.title}</span></button></figure>)}</div>{selected&&<div className="portfolio-viewer" role="dialog" aria-modal="true" aria-label={selected.alt}><button ref={closeButton} onClick={close}>Close image</button><img src={'/images/'+selected.material_id+'.jpg'} alt={selected.alt}/><p>{selected.title}</p></div>}</>;
}
"""


def source_archive(document, revision, previews, package_versions):
    page = validate_document(document)
    if type(revision) is not int or not 1 <= revision <= 9007199254740991:
        raise ValueError('Invalid portfolio revision')
    refs = image_references(page)
    if set(previews) != set(refs):
        raise ValueError('Missing portfolio previews')
    total = 0
    for mid, data in previews.items():
        if type(data) is not bytes or not data or hashlib.sha256(data).hexdigest() != refs[mid]['preview_sha256']:
            raise ValueError('Portfolio preview integrity mismatch')
        total += len(data)
        if total > MAX_PREVIEW_BYTES:
            raise ValueError('Portfolio previews exceed 64 MiB')
    files = {
        'portfolio.json': canonical(page) + b'\n',
        'package.json': canonical({'name': 'photo-portfolio', 'version': '1.0.0', 'private': True, 'engines': {'node': '>=20.9.0'}, 'scripts': {'dev': 'next dev', 'build': 'next build --webpack', 'start': 'next start'}, 'dependencies': package_versions}) + b'\n',
        'app/globals.css': (PORTFOLIO_CSS + '.portfolio .portfolio-grid[data-gallery-layout="single"]{grid-template-columns:minmax(0,1fr)}\n.portfolio nav a{text-decoration:none;padding:4px}\n').encode(),
        'app/Gallery.jsx': _VIEWER.encode(),
        'app/layout.jsx': b"import './globals.css';\nimport page from '../portfolio.json';\nexport const metadata={title:page.name,description:page.headline};\nexport default function Layout({children}){return <html lang=\"en\"><body><main className=\"portfolio\"><nav aria-label=\"Portfolio\"><a href=\"/\">{page.name}</a>{page.categories.map(c=><a key={c.slug} href={'/'+c.slug}>{c.title}</a>)}<a href=\"/about\">About / Contact</a><a href=\"/resume\">Resume</a></nav>{children}</main></body></html>;}\n",
        'app/page.jsx': b"import page from '../portfolio.json';\nexport default function Home(){return <><h1>{page.headline}</h1><p>{page.introduction}</p><div className=\"portfolio-grid\">{page.categories.map(c=><a key={c.slug} href={'/'+c.slug}><img src={'/images/'+c.images[c.hero].material_id+'.jpg'} alt={c.images[c.hero].alt}/><h2>{c.title}</h2><p>{c.description}</p></a>)}</div></>;}\n",
        'app/[slug]/page.jsx': b"import page from '../../portfolio.json';\nimport Gallery from '../Gallery';\nexport const dynamicParams=false;\nexport function generateStaticParams(){return page.categories.map(c=>({slug:c.slug}));}\nexport default async function Category({params}){const {slug}=await params;const c=page.categories.find(c=>c.slug===slug);return <><h1>{c.title}</h1><p>{c.description}</p><Gallery images={c.images} galleryLayout={page.galleryLayout}/></>;}\n",
        'app/about/page.jsx': b"import page from '../../portfolio.json';\nexport default function About(){return <><h1>About {page.name}</h1><p>{page.about}</p><h2>Contact</h2><p>{page.contact.location}</p>{page.contact.email&&<a href={'mailto:'+page.contact.email}>{page.contact.email}</a>}</>;}\n",
        'app/resume/page.jsx': b"import page from '../../portfolio.json';\nexport default function Resume(){return <><h1>Resume</h1>{page.resume.map((s,i)=><section key={i}><h2>{s.heading}</h2>{s.entries.map((e,j)=><article key={j}><h3>{e.title}</h3><p>{e.subtitle}</p><p>{e.dates}</p><p>{e.description}</p></article>)}</section>)}</>;}\n",
        'next.config.mjs': b'export default {};\n',
        '.gitignore': b'node_modules/\n.next/\n.env*\n',
        'README.md': b'# Your photo portfolio\n\nRequires Node.js 20.9 or newer. Run `npm install`, `npm run build`, then `npm start`. Keep the generated package-lock.json and use npm ci for subsequent installs.\n\nEdit portfolio.json for literal text and galleries. Local optimized JPEG previews are included; originals remain independently downloadable from the project photo API. No Studio connection, secrets, or external image services are required at runtime. Saving or exporting does not publish. Deploy through your own hosting account when ready.\n\nsource-manifest.json binds the exact revision, canonical document, assets and every other file hash. It is not a build receipt.\n',
        'asset-manifest.json': canonical({mid: {'sha256': image['sha256'], 'preview_sha256': image['preview_sha256'], 'path': f'public/images/{mid}.jpg'} for mid, image in refs.items()}) + b'\n',
    }
    files.update(_designed_files())
    files['app/globals.css'] += DESIGN_CSS.encode()
    files.update({f'public/images/{mid}.jpg': data for mid, data in previews.items()})
    manifest = {'schema': 'leaf.portfolio-source.v1', 'revision': revision, 'document_sha256': hashlib.sha256(canonical(page)).hexdigest(), 'files': {path: {'sha256': hashlib.sha256(data).hexdigest(), 'size_bytes': len(data)} for path, data in sorted(files.items())}}
    files['source-manifest.json'] = canonical(manifest) + b'\n'
    if sum(map(len, files.values())) > MAX_ARCHIVE_BYTES:
        raise ValueError('Portfolio source exceeds 80 MiB')
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for path, data in sorted(files.items()):
            info = zipfile.ZipInfo(path, (1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data)
    result = output.getvalue()
    if len(result) > MAX_ARCHIVE_BYTES:
        raise ValueError('Portfolio archive exceeds 80 MiB')
    return result


def _designed_files():
    return {
        'app/design.js': DESIGN_JS.encode(),
        'app/layout.jsx': b'''import './globals.css';
import page from '../portfolio.json';
import {appearanceStyle,containerStyle,textStyle,navigationOrder} from './design';
export const metadata={title:page.name,description:page.headline};
export default function Layout({children}){const n=page.nav||{};return <html lang="en"><body><main className="portfolio" style={appearanceStyle(page.appearance)}>{!n.hidden&&<nav aria-label="Portfolio" style={{...containerStyle(n),...textStyle(n.appearance),display:'flex',flexDirection:n.layout}}>{navigationOrder(n).map(group=>group==='home'?!n.hideHome&&<a key={group} href="/" style={textStyle(page.textStyles?.name)}>{n.homeLabel||page.name}</a>:group==='galleries'?page.categories.filter(c=>!c.hidden&&!c.layout?.hidden).map(c=><a key={c.slug} href={'/'+c.slug} style={textStyle(c.textStyles?.navigation)}>{c.navLabel||c.title}</a>):group==='about'?!n.hideAbout&&<a key={group} href="/about">{n.aboutLabel||'About / Contact'}</a>:!n.hideResume&&<a key={group} href="/resume">{n.resumeLabel||'Resume'}</a>)}</nav>}{children}</main></body></html>;}
''',
        'app/page.jsx': b'''import page from '../portfolio.json';
import {textStyle,containerStyle,photoStyle,galleryStyle} from './design';
export default function Home(){return <><h1 style={textStyle(page.textStyles?.headline)}>{page.headline}</h1><p style={textStyle(page.textStyles?.introduction)}>{page.introduction}</p><div className="portfolio-grid" style={galleryStyle(page)}>{page.categories.filter(c=>!c.hidden&&!c.layout?.hidden).map(c=><a key={c.slug} href={'/'+c.slug} style={containerStyle(c.layout)}>{c.images[c.hero]&&!c.images[c.hero].display?.hidden&&<img src={'/images/'+c.images[c.hero].material_id+'.jpg'} alt={c.images[c.hero].alt} style={photoStyle(c.images[c.hero].display,page.appearance)}/>}<h2 style={textStyle(c.textStyles?.title)}>{c.title}</h2><p style={textStyle(c.textStyles?.description)}>{c.description}</p>{!c.images.length&&<p>No photos in this gallery yet.</p>}</a>)}</div></>;}
''',
        'app/[slug]/page.jsx': b'''import page from '../../portfolio.json';
import Gallery from '../Gallery';
import {containerStyle,textStyle} from '../design';
export const dynamicParams=false;
export function generateStaticParams(){return page.categories.map(c=>({slug:c.slug}));}
export default async function Category({params}){const {slug}=await params;const c=page.categories.find(c=>c.slug===slug);return <section style={{...containerStyle(c.layout),display:c.hidden?'none':c.layout?.hidden?'none':undefined}}><h1 style={textStyle(c.textStyles?.title)}>{c.title}</h1><p style={textStyle(c.textStyles?.description)}>{c.description}</p><Gallery page={page} category={c}/></section>;}
''',
        'app/about/page.jsx': b'''import page from '../../portfolio.json';
import {textStyle} from '../design';
export default function About(){const s=page.textStyles||{};return <><h1 style={textStyle(s.aboutHeading)}>{page.labels?.aboutHeading??('About '+page.name)}</h1><p style={textStyle(s.about)}>{page.about}</p><h2 style={textStyle(s.contactHeading)}>{page.labels?.contactHeading??'Contact'}</h2><p style={textStyle(s.location)}>{page.contact.location}</p>{page.contact.email&&<a style={textStyle(s.email)} href={'mailto:'+page.contact.email}>{page.contact.email}</a>}</>;}
''',
        'app/resume/page.jsx': b'''import page from '../../portfolio.json';
import {containerStyle,textStyle} from '../design';
export default function Resume(){return <><h1 style={textStyle(page.textStyles?.resumeHeading)}>{page.labels?.resumeHeading??'Resume'}</h1>{page.resume.map((s,i)=><section key={i} className={s.layout && (s.layout.columns || s.layout.mobileColumns || s.layout.gap !== undefined) ? "design-container" : undefined} style={containerStyle(s.layout)}><h2 style={textStyle(s.headingStyle)}>{s.heading}</h2>{s.entries.map((e,j)=><article key={j} className={e.layout && (e.layout.columns || e.layout.mobileColumns || e.layout.gap !== undefined) ? "design-container" : undefined} style={containerStyle(e.layout)}><h3 style={textStyle(e.textStyles?.title)}>{e.title}</h3><p style={textStyle(e.textStyles?.subtitle)}>{e.subtitle}</p><p style={textStyle(e.textStyles?.dates)}>{e.dates}</p><p style={textStyle(e.textStyles?.description)}>{e.description}</p></article>)}</section>)}</>;}
''',
        'app/Gallery.jsx': b'''"use client";
import {useEffect,useRef,useState} from 'react';
import {photoStyle,photoSpanStyle,textStyle,galleryStyle} from './design';
const photoVersion=image=>JSON.stringify([image.material_id,image.preview_sha256||'']);
function Photograph({image,page,attempt,onRetry,onOpen,onRetryFocus}){
 const [result,setResult]=useState(null),opener=useRef(null),element=useRef(null);
 const version=photoVersion(image),settled=result?.version===version&&result.attempt===attempt;
 const failed=settled&&result.failed;
 const settle=(node,failed)=>{if(node===element.current)setResult({version,attempt,failed});};
 useEffect(()=>{const node=element.current;if(node?.complete)settle(node,!node.naturalWidth);},[version,attempt]);
 const retry=()=>{onRetry();if(onRetryFocus)onRetryFocus();else opener.current?.focus();};
 const style=photoStyle(image.display,page.appearance);
 const picture=failed
  ? <span role="img" aria-label={'Photograph unavailable: '+image.alt} style={{...style,display:'grid',placeItems:'center',minHeight:'12rem',boxSizing:'border-box',border:'1px solid currentColor'}}>Photograph unavailable</span>
  : <img ref={element} key={JSON.stringify([version,attempt])} loading={onOpen?'lazy':undefined} src={'/images/'+image.material_id+'.jpg'+(attempt?'?retry='+attempt:'')} alt={image.alt} aria-busy={!settled}
     onLoad={event=>settle(event.currentTarget,false)}
     onError={event=>settle(event.currentTarget,true)} style={style}/>;
 return <>{onOpen?<button ref={opener} data-photo-opener="" style={{width:'100%'}} aria-label={'View '+image.alt} onClick={e=>onOpen(image,e.currentTarget)}>{picture}<span style={textStyle(image.captionStyle)}>{image.title}</span></button>:picture}
  {failed&&<div role="status"><p>The photo could not load. Check your connection and try again.</p><button style={{marginTop:'0.5rem',textDecoration:'underline'}} onClick={retry}>Retry photo</button></div>}</>;
}
export default function Gallery({page,category}){
 const [selectedId,setSelectedId]=useState(null),trigger=useRef(null),closeButton=useRef(null),dialog=useRef(null),grid=useRef(null),restoreBackground=useRef(()=>{}),emptyStatus=useRef(null);
 const [attempts,setAttempts]=useState({});
 const recovery=image=>{
  const version=photoVersion(image);
  return {attempt:attempts[version]||0,onRetry:()=>setAttempts(previous=>({...previous,[version]:(previous[version]||0)+1}))};
 };
 const visibleImages=category.images.filter(image=>!image.display?.hidden);
 const selected=visibleImages.find(image=>image.material_id===selectedId)||null;
 const currentImages=useRef(visibleImages);currentImages.current=visibleImages;
 const close=()=>{
  restoreBackground.current();setSelectedId(null);
  const opened=trigger.current;trigger.current=null;
  if(opened?.button.isConnected){opened.button.focus();return;}
  const buttons=grid.current?.querySelectorAll('[data-photo-opener]')||[];
  const fallback=buttons.length?buttons[Math.min(opened?.index??0,buttons.length-1)]:emptyStatus.current;
  fallback?.focus();
 };
 useEffect(()=>{setSelectedId(null);trigger.current=null;},[category.slug]);
 useEffect(()=>{
  const opened=trigger.current;
  if(opened){
   const position=currentImages.current.findIndex(image=>image.material_id===opened.materialId);
   if(position>=0)opened.index=position;
  }
  if(selectedId&&!selected)close();
 },[category.images,selectedId,selected]);
 useEffect(()=>{
   if(!selected)return;
   const background=[];let branch=dialog.current;
   while(branch&&branch!==document.body){
    for(const sibling of branch.parentElement.children)if(sibling!==branch){background.push([sibling,Boolean(sibling.inert)]);sibling.inert=true;}
    branch=branch.parentElement;
   }
   const restore=()=>{for(const [node,wasInert]of background)node.inert=wasInert;};
   restoreBackground.current=restore;
  const key=e=>{
   if((e.key==='ArrowLeft'||e.key==='ArrowRight')&&!e.altKey&&!e.ctrlKey&&!e.metaKey&&!e.shiftKey){
    e.preventDefault();
    const images=currentImages.current;
    setSelectedId(current=>{
     const index=images.findIndex(image=>image.material_id===current);
     return index<0?current:images[Math.max(0,Math.min(images.length-1,index+(e.key==='ArrowRight'?1:-1)))].material_id;
    });
   }
   if(e.key==='Escape')close();
   if(e.key==='Tab'){
    const buttons=[...(dialog.current?.querySelectorAll('button:not([disabled])')||[])];
    if(buttons.length){
     e.preventDefault();
     const index=buttons.indexOf(document.activeElement);
     const next=buttons[index<0?0:(index+(e.shiftKey?-1:1)+buttons.length)%buttons.length];
     next.focus();
     if(next!==closeButton.current)next.scrollIntoView({block:'center',inline:'nearest'});
    }
   }
  };
  const viewport=window.visualViewport;
  const panel=dialog.current;
  const fitVisualViewport=()=>{
   if(!viewport||!panel)return;
   if(viewport.scale===1){
    panel.removeAttribute('data-visual-zoom');
    panel.style.inset='';
    panel.style.width='';
    panel.style.height='';
    panel.style.padding='';
    return;
   }
   const zoom=panel.currentCSSZoom||1;
   const width=viewport.width/zoom;
   const height=viewport.height/zoom;
   // Leave room for the focus outline while the localized label wraps.
   const padding=Math.max(6,Math.min(24,width/12,height/12));
   panel.setAttribute('data-visual-zoom','');
   panel.style.inset=`${viewport.offsetTop/zoom}px auto auto ${viewport.offsetLeft/zoom}px`;
   panel.style.width=`${width}px`;
   panel.style.height=`${height}px`;
   panel.style.padding=`${padding}px`;
  };
  let resizeFrame=null;
  let keepFocus=false;
  const updateViewport=()=>{
   if(resizeFrame!==null)return;
   resizeFrame=window.requestAnimationFrame(()=>{
    resizeFrame=null;
    fitVisualViewport();
    if(!keepFocus)return;
    keepFocus=false;
    const active=document.activeElement;
    if(active===document.body||active===document.documentElement||active===dialog.current){
     closeButton.current?.focus();
    }else if(active!==closeButton.current&&dialog.current?.contains(active)){
     active.scrollIntoView({block:'center',inline:'nearest'});
    }
   });
  };
  const handleResize=()=>{
   keepFocus=true;
   updateViewport();
  };
  fitVisualViewport();
  window.addEventListener('resize',handleResize);
  viewport?.addEventListener('resize',handleResize);
  viewport?.addEventListener('scroll',updateViewport);
  window.addEventListener('keydown',key);
  return()=>{
   window.removeEventListener('resize',handleResize);
   viewport?.removeEventListener('resize',handleResize);
   viewport?.removeEventListener('scroll',updateViewport);
   if(resizeFrame!==null)window.cancelAnimationFrame(resizeFrame);
   window.removeEventListener('keydown',key);
   restore();
   if(restoreBackground.current===restore)restoreBackground.current=()=>{};
  };
 },[Boolean(selected)]);
 useEffect(()=>{if(selectedId)closeButton.current?.focus();},[selectedId,selected?.preview_sha256]);
 const open=(image,button)=>{trigger.current={button,materialId:image.material_id,index:visibleImages.indexOf(image)};setSelectedId(image.material_id);};
 return <>{!visibleImages.length&&<p ref={emptyStatus} role="status" tabIndex={-1}>No photos in this gallery yet.</p>}<div ref={grid} className="portfolio-grid" data-gallery-layout={page.galleryLayout||'grid'} style={galleryStyle(page,category)}>{visibleImages.map(image=><figure key={image.material_id} style={photoSpanStyle(image.display,page,category)}><Photograph {...recovery(image)} image={image} page={page} onOpen={open}/></figure>)}</div>{selected&&<div ref={dialog} className="portfolio-viewer" role="dialog" aria-modal="true" aria-label={selected.alt}><button ref={closeButton} onClick={close}>{page.labels?.viewerClose||'Close image'}</button><Photograph key={photoVersion(selected)} {...recovery(selected)} image={selected} page={page} onRetryFocus={()=>closeButton.current?.focus()}/><p style={textStyle(selected.captionStyle)}>{selected.title}</p></div>}</>;
}
''',
    }
