"""
Survey Photo Organizer
by praet0rian (https://github.com/0xpraet0rian)
Single pywebview window — Leaflet map + thumbnail gallery
"""

import os, sys, math, json, base64, threading, re, io, datetime, shutil, zipfile
import xml.etree.ElementTree as ET
from PIL import Image
from PIL.ExifTags import TAGS, GPSTAGS
import webview

# ── GPS / EXIF helpers ─────────────────────────────────────────────────────────

def dms_to_dd(dms, ref):
    d, m, s = dms
    dd = float(d) + float(m)/60 + float(s)/3600
    if ref in ('S','W'): dd = -dd
    return dd

def get_exif_data(path):
    result = {'gps': None, 'dt': None}
    try:
        img = Image.open(path)
        exif = img._getexif()
        if not exif: return result
        for tag_id, val in exif.items():
            tag = TAGS.get(tag_id, '')
            if tag == 'GPSInfo':
                gps = {}
                for k,v in val.items(): gps[GPSTAGS.get(k,k)] = v
                if 'GPSLatitude' in gps:
                    lat = dms_to_dd(gps['GPSLatitude'], gps.get('GPSLatitudeRef','N'))
                    lon = dms_to_dd(gps['GPSLongitude'], gps.get('GPSLongitudeRef','E'))
                    result['gps'] = (lat, lon)
            elif tag in ('DateTimeOriginal','DateTime','DateTimeDigitized'):
                if result['dt'] is None:
                    try: result['dt'] = datetime.datetime.strptime(val, '%Y:%m:%d %H:%M:%S')
                    except: pass
    except: pass
    return result

def parse_filename_dt(fname):
    m = re.search(r'(\d{8})[\s_-]?(\d{6})', fname)
    if m:
        try: return datetime.datetime.strptime(m.group(1)+m.group(2), '%Y%m%d%H%M%S')
        except: pass
    return None

def haversine_m(lat1,lon1,lat2,lon2):
    R=6_371_000
    p1,p2=math.radians(lat1),math.radians(lat2)
    dp=math.radians(lat2-lat1); dl=math.radians(lon2-lon1)
    a=math.sin(dp/2)**2+math.cos(p1)*math.cos(p2)*math.sin(dl/2)**2
    return 2*R*math.asin(math.sqrt(a))

# ── KML/KMZ parser — broad detection ──────────────────────────────────────────

def _parse_kml_tree(root):
    """
    Detect KM markers from any KML tree using multiple strategies:
    1. Placemarks named 'KM NNN+NNN' (our file)
    2. Placemarks named with pure numbers that look like chainage (e.g. '104500')
    3. Placemarks whose name contains a number and whose description mentions 'km'
    4. Waypoints from GPX-style KML folders named 'Waypoints'
    """
    # Try all known namespace variants
    namespaces = [
        {'kml':'http://www.opengis.net/kml/2.2'},
        {'kml':'http://www.opengis.net/kml/2.3'},
        {'kml':'http://earth.google.com/kml/2.2'},
        {'kml':'http://earth.google.com/kml/2.1'},
        {},  # no namespace
    ]

    placemarks = []
    for ns in namespaces:
        if ns:
            found = root.findall('.//kml:Placemark', ns)
        else:
            # strip namespace tags
            found = [el for el in root.iter() if el.tag.endswith('}Placemark') or el.tag=='Placemark']
        if found:
            placemarks = found
            break

    def get_text(el, tag):
        """Get child tag text, trying with and without namespace."""
        for child in el:
            if child.tag.endswith('}'+tag) or child.tag==tag:
                if child.text: return child.text.strip()
        return None

    def get_coords(pm):
        """Find coordinates anywhere under placemark."""
        for el in pm.iter():
            if el.tag.endswith('}coordinates') or el.tag=='coordinates':
                if el.text:
                    parts = el.text.strip().split(',')
                    if len(parts)>=2:
                        try: return float(parts[0]),float(parts[1])
                        except: pass
        return None,None

    markers = []
    seen = set()

    for pm in placemarks:
        name = get_text(pm, 'name') or ''
        lon, lat = get_coords(pm)
        if lon is None: continue

        km_m = None
        label = None

        # Strategy 1: 'KM NNN+NNN' or 'km NNN+NNN'
        m = re.match(r'[Kk][Mm]\s*(\d+)\+(\d+(?:\.\d+)?)', name)
        if m:
            km_m = float(m.group(1))*1000 + float(m.group(2))
            label = name.strip()

        # Strategy 2: Pure chainage number like '104500' or '104+500'
        if km_m is None:
            m = re.match(r'^(\d{2,3})\+(\d{3}(?:\.\d+)?)$', name)
            if m:
                km_m = float(m.group(1))*1000 + float(m.group(2))
                label = f'KM {m.group(1)}+{m.group(2)}'

        # Strategy 3: Pure number that looks like metres (e.g. 84000, 84500)
        if km_m is None:
            m = re.match(r'^(\d{4,6})(?:\.\d+)?$', name)
            if m:
                val = float(m.group(1))
                if 1000 <= val <= 999999:  # plausible chainage in metres
                    km_m = val
                    km = int(val)//1000
                    rest = int(val)%1000
                    label = f'KM {km}+{rest:03d}'

        # Strategy 4: Name contains something like 'Km 84' or 'pk 84' (French)
        if km_m is None:
            m = re.search(r'(?:km|pk|kp)\s*(\d+(?:[+.]\d+)?)', name, re.IGNORECASE)
            if m:
                raw = m.group(1).replace('+','.')
                try:
                    val = float(raw)
                    km_m = val * 1000 if val < 1000 else val
                    label = f'KM {int(km_m)//1000}+{int(km_m)%1000:03d}'
                except: pass

        if km_m is not None and label:
            key = f'{lat:.5f},{lon:.5f}'
            if key not in seen:
                seen.add(key)
                markers.append({'label':label,'km_m':km_m,'lat':lat,'lon':lon})

    # Collect LineString segments
    segments = []
    for el in root.iter():
        if el.tag.endswith('}coordinates') or el.tag=='coordinates':
            pts = [p.split(',') for p in (el.text or '').strip().split()]
            coords = []
            for p in pts:
                if len(p)>=2:
                    try: coords.append([float(p[1]),float(p[0])])
                    except: pass
            if len(coords)>=2:
                segments.append(coords)

    markers.sort(key=lambda x: x['km_m'])
    return markers, segments


def parse_kml(kml_path):
    """Parse KML or KMZ file."""
    path_lower = kml_path.lower()

    if path_lower.endswith('.kmz'):
        with zipfile.ZipFile(kml_path, 'r') as z:
            # find the main kml file inside
            kml_names = [n for n in z.namelist() if n.lower().endswith('.kml')]
            if not kml_names:
                raise ValueError('No KML file found inside KMZ')
            # prefer doc.kml
            main = next((n for n in kml_names if os.path.basename(n).lower()=='doc.kml'), kml_names[0])
            with z.open(main) as f:
                tree = ET.parse(f)
    else:
        tree = ET.parse(kml_path)

    root = tree.getroot()
    markers, segments = _parse_kml_tree(root)
    return markers, segments


def nearest_km(lat,lon,markers):
    if not markers: return None,None,None
    best=min(markers,key=lambda m:haversine_m(lat,lon,m['lat'],m['lon']))
    return best['label'],best['km_m'],haversine_m(lat,lon,best['lat'],best['lon'])

# ── Thumbnail helper ───────────────────────────────────────────────────────────

def make_thumb_b64(path, size=(160,120)):
    img=Image.open(path)
    img.thumbnail(size, Image.LANCZOS)
    try:
        exif=img._getexif()
        if exif:
            for tag_id,val in exif.items():
                if TAGS.get(tag_id)=='Orientation':
                    ops={3:Image.ROTATE_180,6:Image.ROTATE_270,8:Image.ROTATE_90}
                    if val in ops: img=img.transpose(ops[val])
    except: pass
    buf=io.BytesIO()
    img.save(buf,'JPEG',quality=72)
    return base64.b64encode(buf.getvalue()).decode()

# ── Python API exposed to JS ───────────────────────────────────────────────────

class Api:
    def __init__(self):
        self.markers=[]
        self.segments=[]
        self.photos=[]
        self.selected=set()
        self._window=None
        self._folder=None

    def set_window(self, w):
        self._window=w

    def _js(self, code):
        if self._window:
            try: self._window.evaluate_js(code)
            except: pass

    # ── KML/KMZ loading ───────────────────────────────────────────────────────

    def load_kml(self):
        try:
            path=self._window.create_file_dialog(
                webview.OPEN_DIALOG,
                file_types=('KML files (*.kml)', 'KMZ files (*.kmz)', 'All files (*.*)')
            )
        except Exception as e:
            return {'ok':False,'msg':f'Dialog error: {e}'}
        if not path: return {'ok':False,'msg':'Cancelled'}
        try:
            self.markers,self.segments=parse_kml(path[0])
            if self.photos: self._assign_km()
            return {'ok':True,'markers':self.markers,'segments':self.segments,
                    'msg':f'{len(self.markers)} km markers loaded from {os.path.basename(path[0])}'}
        except Exception as e:
            return {'ok':False,'msg':str(e)}

    # ── Photo loading ──────────────────────────────────────────────────────────

    def load_photos(self):
        try:
            folder=self._window.create_file_dialog(webview.FOLDER_DIALOG)
        except Exception as e:
            return {'ok':False,'msg':f'Dialog error: {e}'}
        if not folder: return {'ok':False,'msg':'Cancelled'}
        self._folder=folder[0]
        exts={'.jpg','.jpeg','.png','.tif','.tiff'}
        files=[]
        for root,dirs,fnames in os.walk(self._folder):
            dirs.sort()
            for f in sorted(fnames):
                if os.path.splitext(f)[1].lower() in exts:
                    files.append(os.path.join(root,f))
        if not files:
            return {'ok':False,'msg':'No images found in folder or subfolders'}

        self.selected.clear()
        self.photos=[]
        total=len(files)

        def _load():
            raw=[]; no_gps=0
            for i,p in enumerate(files):
                exif=get_exif_data(p)
                fname=os.path.basename(p)
                dt=exif['dt'] or parse_filename_dt(fname)
                raw.append({
                    'path':p,'name':fname,
                    'rel':os.path.relpath(p,self._folder),
                    'gps':exif['gps'],
                    'dt':dt.isoformat() if dt else None,
                    'dt_obj':dt,
                    'km_label':None,'km_m':None,'dist_m':None,'thumb':None,
                })
                if not exif['gps']: no_gps+=1
                if i%20==0:
                    self._js(f"setProgress({int(i/total*50)},'Reading EXIF ({i}/{total})...')")

            gps_photos=[p for p in raw if p['gps']]
            nogps_photos=[p for p in raw if not p['gps']]
            self.photos=gps_photos
            self._assign_km()
            gps_sorted=sorted(gps_photos,key=lambda x:(x['km_m'] or 0))
            for ph in nogps_photos:
                if ph['dt_obj'] and gps_sorted:
                    def dt_dist(g,ph=ph):
                        if g['dt_obj']: return abs((g['dt_obj']-ph['dt_obj']).total_seconds())
                        return float('inf')
                    nearest_gps=sorted(gps_sorted,key=dt_dist)[:1]
                    if nearest_gps and nearest_gps[0]['km_label']:
                        ph['km_label']=nearest_gps[0]['km_label']
                        ph['km_m']=nearest_gps[0]['km_m']
                        ph['inferred']=True
                self.photos.append(ph)

            def sort_key(x):
                km=x['km_m'] if x['km_m'] is not None else float('inf')
                dt=x['dt_obj'].timestamp() if x['dt_obj'] else 0
                return (km,dt)
            self.photos.sort(key=sort_key)

            total2=len(self.photos)
            chunk=[]
            for i,ph in enumerate(self.photos):
                try: ph['thumb']=make_thumb_b64(ph['path'])
                except: ph['thumb']=''
                if i%10==0:
                    self._js(f"setProgress({50+int(i/total2*50)},'Thumbnails ({i}/{total2})...')")
                chunk.append({
                    'path':ph['path'],'name':ph['name'],'rel':ph['rel'],
                    'thumb':ph['thumb'],
                    'km_label':ph.get('km_label') or '',
                    'km_m':ph.get('km_m'),
                    'dist_m':ph.get('dist_m'),
                    'lat':ph['gps'][0] if ph['gps'] else None,
                    'lon':ph['gps'][1] if ph['gps'] else None,
                    'has_gps':ph['gps'] is not None,
                    'inferred':ph.get('inferred',False),
                    'dt':ph['dt'],
                })
                if len(chunk)==30 or i==total2-1:
                    self._js(f"addPhotoChunk({json.dumps(chunk)})")
                    chunk=[]

            msg=f'{total2} photos loaded'
            if no_gps: msg+=f' ({no_gps} no GPS, grouped by timestamp)'
            self._js(f"loadingDone('{msg}')")

        threading.Thread(target=_load,daemon=True).start()
        return {'ok':True,'msg':'Loading...','total':total}

    def _assign_km(self):
        for ph in self.photos:
            if ph['gps']:
                label,km_m,dist=nearest_km(ph['gps'][0],ph['gps'][1],self.markers)
                ph['km_label']=label; ph['km_m']=km_m; ph['dist_m']=dist

    # ── File operations (right-click menu) ────────────────────────────────────

    def ctx_open_explorer(self, paths):
        """Open Explorer with first selected file highlighted."""
        if not paths: return {'ok':False,'msg':'No files'}
        import subprocess
        if sys.platform=='win32':
            # /select highlights the file in its folder
            p=os.path.abspath(paths[0])
            subprocess.Popen(f'explorer /select,"{p}"', shell=True)
        else:
            subprocess.Popen(['xdg-open', os.path.dirname(paths[0])])
        return {'ok':True}

    def ctx_open_file(self, path):
        if sys.platform=='win32': os.startfile(path)
        else:
            import subprocess; subprocess.Popen(['xdg-open',path])
        return {'ok':True}

    def ctx_copy(self, paths, dest_folder):
        """Copy files to dest_folder (creating it if needed)."""
        try:
            os.makedirs(dest_folder, exist_ok=True)
            for p in paths:
                shutil.copy2(p, os.path.join(dest_folder, os.path.basename(p)))
            return {'ok':True,'msg':f'Copied {len(paths)} file(s) to {dest_folder}'}
        except Exception as e:
            return {'ok':False,'msg':str(e)}

    def ctx_move(self, paths, dest_folder):
        """Move files to dest_folder."""
        try:
            os.makedirs(dest_folder, exist_ok=True)
            moved=[]
            for p in paths:
                dst=os.path.join(dest_folder,os.path.basename(p))
                shutil.move(p,dst)
                moved.append(dst)
            # Update internal paths
            path_map={p:moved[i] for i,p in enumerate(paths)}
            for ph in self.photos:
                if ph['path'] in path_map:
                    ph['path']=path_map[ph['path']]
            return {'ok':True,'msg':f'Moved {len(paths)} file(s) to {dest_folder}'}
        except Exception as e:
            return {'ok':False,'msg':str(e)}

    def ctx_exclude(self, paths):
        """Remove photos from the current session (does not delete files)."""
        path_set=set(paths)
        self.photos=[p for p in self.photos if p['path'] not in path_set]
        self.selected-=path_set
        return {'ok':True,'msg':f'Excluded {len(paths)} photo(s) from session'}

    def pick_folder(self):
        """Let user pick a destination folder."""
        try:
            folder=self._window.create_file_dialog(webview.FOLDER_DIALOG)
        except Exception as e:
            return {'ok':False,'msg':str(e)}
        if not folder: return {'ok':False,'msg':'Cancelled'}
        return {'ok':True,'folder':folder[0]}

    def get_km_folder(self, km_label):
        """Return path of auto-named KM subfolder inside the source folder."""
        base=self._folder or os.path.expanduser('~')
        safe=re.sub(r'[^\w+.]','_',km_label)
        return os.path.join(base, safe)

    def get_markers(self):
        return {'markers':self.markers,'segments':self.segments}


# ── HTML UI ────────────────────────────────────────────────────────────────────

HTML = r"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<title>Survey Photo Organizer</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"/>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<style>
:root{
  --bg:#0d0d0d;
  --bg2:#161616;
  --bg3:#1f1f1f;
  --border:#2a2a2a;
  --orange:#e07b00;
  --orange2:#ff9500;
  --orange-dim:#7a4400;
  --text:#d0d0d0;
  --text-dim:#777;
  --sel:#e07b0033;
  --hi:#e07b0066;
}
*{box-sizing:border-box;margin:0;padding:0;}
body{font-family:'Segoe UI',sans-serif;background:var(--bg);color:var(--text);
     display:flex;flex-direction:column;height:100vh;overflow:hidden;}

/* ── Titlebar ── */
#titlebar{
  display:flex;align-items:center;gap:10px;
  padding:5px 12px;background:#0a0a0a;border-bottom:2px solid var(--orange);
  flex-shrink:0;
}
#titlebar .logo{color:var(--orange);font-size:18px;font-weight:700;letter-spacing:1px;}
#titlebar .sub{color:var(--text-dim);font-size:10px;margin-top:1px;}
#titlebar .credit{margin-left:auto;font-size:10px;color:#555;}
#titlebar .credit a{color:var(--orange-dim);text-decoration:none;}
#titlebar .credit a:hover{color:var(--orange);}

/* ── Toolbar ── */
#toolbar{
  display:flex;align-items:center;gap:5px;padding:5px 10px;
  background:var(--bg2);border-bottom:1px solid var(--border);flex-shrink:0;flex-wrap:wrap;
}
button{
  background:var(--bg3);color:var(--text);border:1px solid #333;border-radius:3px;
  padding:4px 11px;cursor:pointer;font-size:12px;white-space:nowrap;
  transition:background 0.15s,border-color 0.15s;
}
button:hover{background:#2a2a2a;border-color:var(--orange);}
button.primary{background:var(--orange-dim);border-color:var(--orange);color:#fff;}
button.primary:hover{background:var(--orange);}
#filter-input{
  background:var(--bg3);border:1px solid #333;color:var(--text);border-radius:3px;
  padding:4px 8px;font-size:12px;width:110px;outline:none;
}
#filter-input:focus{border-color:var(--orange);}
.sep{color:#333;margin:0 2px;user-select:none;}
#status-bar{margin-left:auto;font-size:11px;color:var(--text-dim);white-space:nowrap;}
#sel-count{color:var(--orange);font-weight:bold;}

/* ── Main ── */
#main{display:flex;flex:1;overflow:hidden;}

/* ── Sidebar ── */
#sidebar{
  width:145px;flex-shrink:0;background:#0a0a0a;
  border-right:1px solid var(--border);display:flex;flex-direction:column;
}
#sidebar h3{
  font-size:10px;color:var(--orange);padding:7px 8px 4px;
  text-transform:uppercase;letter-spacing:1.5px;border-bottom:1px solid var(--border);
}
#km-list{flex:1;overflow-y:auto;}
#km-list div{
  padding:5px 8px;cursor:pointer;font-size:11px;font-family:monospace;
  border-bottom:1px solid #1a1a1a;white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis;transition:background 0.1s;
}
#km-list div:hover{background:var(--bg3);color:var(--orange);}
#km-list div.active{background:var(--orange-dim);color:#fff;border-left:3px solid var(--orange);}

/* ── Content ── */
#content{flex:1;display:flex;flex-direction:column;overflow:hidden;}

/* ── Map ── */
#map-wrap{height:45%;flex-shrink:0;position:relative;border-bottom:2px solid var(--border);}
#map{width:100%;height:100%;}
#map-resize{
  position:absolute;bottom:0;left:0;right:0;height:5px;
  cursor:ns-resize;background:var(--border);z-index:1000;
}
#map-resize:hover{background:var(--orange);}

/* ── Gallery ── */
#gallery-wrap{flex:1;overflow-y:auto;padding:8px;background:var(--bg);}
#gallery{display:flex;flex-wrap:wrap;gap:6px;}

.thumb-tile{
  width:160px;cursor:pointer;border-radius:4px;overflow:hidden;
  border:2px solid var(--border);background:var(--bg2);
  transition:border-color 0.12s;position:relative;user-select:none;
}
.thumb-tile:hover{border-color:#444;}
.thumb-tile.selected{border-color:var(--orange);background:var(--sel);}
.thumb-tile.highlighted{border-color:var(--orange2);box-shadow:0 0 8px var(--orange2)44;}
.thumb-tile.no-gps{opacity:0.75;}
.thumb-tile.inferred{border-style:dashed;}
.thumb-img{width:160px;height:120px;object-fit:cover;display:block;background:#111;}
.thumb-cap{padding:3px 5px 4px;font-size:10px;color:#888;line-height:1.4;}
.thumb-cap .km{color:var(--orange);font-weight:bold;font-size:10px;}
.thumb-cap .nogps{color:#c87000;font-size:9px;}
.thumb-cap .fname{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:#aaa;}
.sel-badge{
  position:absolute;top:4px;right:4px;background:var(--orange);color:#000;
  border-radius:50%;width:17px;height:17px;font-size:10px;font-weight:bold;
  display:none;align-items:center;justify-content:center;
}
.thumb-tile.selected .sel-badge{display:flex;}

/* ── Context menu ── */
#ctx-menu{
  position:fixed;z-index:9000;background:var(--bg2);
  border:1px solid var(--orange);border-radius:4px;
  box-shadow:0 4px 20px #000a;min-width:200px;display:none;
  font-size:13px;overflow:hidden;
}
#ctx-menu.visible{display:block;}
.ctx-item{
  padding:8px 14px;cursor:pointer;display:flex;align-items:center;gap:8px;
  border-bottom:1px solid var(--border);
}
.ctx-item:last-child{border-bottom:none;}
.ctx-item:hover{background:var(--orange-dim);color:#fff;}
.ctx-item .icon{font-size:14px;width:18px;text-align:center;}
.ctx-item.danger:hover{background:#6b0000;}
.ctx-sep{height:1px;background:var(--border);margin:2px 0;}
.ctx-label{
  padding:4px 14px;font-size:10px;color:var(--text-dim);
  text-transform:uppercase;letter-spacing:1px;
}

/* ── Progress ── */
#progress-overlay{
  position:fixed;inset:0;background:#000c;z-index:9999;
  display:none;flex-direction:column;align-items:center;justify-content:center;gap:14px;
}
#progress-overlay.visible{display:flex;}
#progress-bar-wrap{background:#222;border:1px solid var(--orange);border-radius:4px;width:360px;height:14px;overflow:hidden;}
#progress-bar{background:var(--orange);height:100%;width:0%;transition:width 0.2s;}
#progress-msg{color:#aaa;font-size:12px;}

/* ── Map styles ── */
.km-flag{
  background:var(--orange);color:#000;padding:2px 7px;
  border-radius:3px;font-size:11px;font-weight:800;font-family:monospace;
  white-space:nowrap;border:2px solid #000;
  box-shadow:0 2px 8px #000a;pointer-events:none;
  text-shadow:none;
}
.km-dot{
  width:12px;height:12px;border-radius:50%;
  background:var(--orange);border:2px solid #000;
  box-shadow:0 0 6px var(--orange);
}
.photo-pin-wrap{
  width:40px;height:40px;cursor:pointer;
}
.photo-pin{
  width:40px;height:40px;border-radius:50%;overflow:hidden;
  border:3px solid #555;box-shadow:0 2px 6px #000a;
  transition:border-color 0.15s;
}
.photo-pin img{width:100%;height:100%;object-fit:cover;}
.photo-pin-wrap.selected .photo-pin{border-color:var(--orange);}
.photo-pin-wrap.highlighted .photo-pin{border-color:var(--orange2);box-shadow:0 0 10px var(--orange2);}
.photo-pin-wrap.no-gps .photo-pin{border-color:#c87000;border-style:dashed;}
.leaflet-popup-content{min-width:210px;font-family:'Segoe UI',sans-serif;}
.popup-img{width:100%;border-radius:3px;margin-bottom:5px;}
.popup-name{font-weight:bold;font-size:12px;color:#222;}
.popup-km{color:var(--orange);font-size:11px;margin:2px 0;}
.popup-dt{font-size:10px;color:#888;}

/* scrollbar */
::-webkit-scrollbar{width:5px;height:5px;}
::-webkit-scrollbar-track{background:var(--bg);}
::-webkit-scrollbar-thumb{background:#333;border-radius:3px;}
::-webkit-scrollbar-thumb:hover{background:var(--orange-dim);}
</style>
</head>
<body>

<!-- Titlebar -->
<div id="titlebar">
  <div>
    <div class="logo">📍 Survey Photo Organizer</div>
    <div class="sub">Linear infrastructure photo management</div>
  </div>
  <div class="credit">by <a href="https://github.com/0xpraet0rian" target="_blank">praet0rian (mark0)</a></div>
</div>

<!-- Toolbar -->
<div id="toolbar">
  <button class="primary" onclick="loadKml()">📂 Load KML/KMZ</button>
  <button class="primary" onclick="loadPhotos()">🖼 Load Photos</button>
  <span class="sep">|</span>
  <input id="filter-input" placeholder="Filter: 82+000" oninput="applyFilter()">
  <button onclick="clearFilter()">✕</button>
  <span class="sep">|</span>
  <button onclick="selectAll()">Select All</button>
  <button onclick="deselectAll()">Deselect All</button>
  <div id="status-bar">
    <span id="sel-count">0</span> selected &nbsp;·&nbsp; <span id="total-count">0</span> shown
  </div>
</div>

<!-- Progress -->
<div id="progress-overlay">
  <div id="progress-msg">Loading...</div>
  <div id="progress-bar-wrap"><div id="progress-bar"></div></div>
</div>

<!-- Context menu -->
<div id="ctx-menu">
  <div class="ctx-label" id="ctx-title">1 photo selected</div>
  <div class="ctx-item" onclick="ctxOpenExplorer()"><span class="icon">📂</span> Show in Explorer</div>
  <div class="ctx-item" onclick="ctxOpenFile()"><span class="icon">🖼</span> Open Photo</div>
  <div class="ctx-sep"></div>
  <div class="ctx-item" onclick="ctxCopyToKm()"><span class="icon">📋</span> Copy to KM folder</div>
  <div class="ctx-item" onclick="ctxMoveToKm()"><span class="icon">✂</span> Move to KM folder</div>
  <div class="ctx-item" onclick="ctxCopyTo()"><span class="icon">📁</span> Copy to folder…</div>
  <div class="ctx-item" onclick="ctxMoveTo()"><span class="icon">📦</span> Move to folder…</div>
  <div class="ctx-sep"></div>
  <div class="ctx-item danger" onclick="ctxExclude()"><span class="icon">🚫</span> Exclude from session</div>
</div>

<!-- Main -->
<div id="main">
  <div id="sidebar">
    <h3>KM Markers</h3>
    <div id="km-list"></div>
  </div>
  <div id="content">
    <div id="map-wrap">
      <div id="map"></div>
      <div id="map-resize"></div>
    </div>
    <div id="gallery-wrap">
      <div id="gallery"></div>
    </div>
  </div>
</div>

<script>
// ── State ──────────────────────────────────────────────────────────────────────
var photos=[], selected=new Set(), highlighted=null, filterKm='';
var pinLayers={}, ctxPaths=[], ctxKmLabel=null;
var _lastClickIdx=0;

// ── Map ────────────────────────────────────────────────────────────────────────
var map=L.map('map',{preferCanvas:true}).setView([45.35,22.28],10);
L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png',{
  maxZoom:19, attribution:'© OpenStreetMap'
}).addTo(map);
var routeGroup=L.layerGroup().addTo(map);
var pinGroup=L.layerGroup().addTo(map);
var kmGroup=L.layerGroup().addTo(map);

// Map resize drag
(function(){
  var el=document.getElementById('map-resize');
  var mw=document.getElementById('map-wrap');
  var drag=false,sy=0,sh=0;
  el.addEventListener('mousedown',function(e){drag=true;sy=e.clientY;sh=mw.offsetHeight;document.body.style.userSelect='none';});
  document.addEventListener('mousemove',function(e){if(!drag)return;mw.style.height=Math.max(100,Math.min(window.innerHeight-150,sh+(e.clientY-sy)))+'px';map.invalidateSize();});
  document.addEventListener('mouseup',function(){drag=false;document.body.style.userSelect='';});
})();

// ── Load KML ───────────────────────────────────────────────────────────────────
function loadKml(){
  setStatus('Opening file dialog...');
  pywebview.api.load_kml().then(function(res){
    if(!res){setStatus('No response'); return;}
    if(!res.ok){setStatus(res.msg); if(res.msg!=='Cancelled') alert(res.msg); return;}
    // Sidebar
    var list=document.getElementById('km-list');
    list.innerHTML='';
    res.markers.forEach(function(m){
      var d=document.createElement('div');
      d.textContent=m.label;
      d.onclick=function(){
        document.querySelectorAll('#km-list div').forEach(e=>e.classList.remove('active'));
        d.classList.add('active');
        filterKm=m.label.replace('KM ','').trim();
        document.getElementById('filter-input').value=filterKm;
        applyFilter();
        map.setView([m.lat,m.lon],13);
      };
      list.appendChild(d);
    });
    // Route
    routeGroup.clearLayers();
    res.segments.forEach(function(seg){
      L.polyline(seg,{color:'#e07b00',weight:3,opacity:0.8}).addTo(routeGroup);
    });
    // KM markers
    kmGroup.clearLayers();
    res.markers.forEach(function(m){
      // Dot
      L.circleMarker([m.lat,m.lon],{
        radius:7,color:'#000',weight:2,fillColor:'#e07b00',fillOpacity:1,zIndexOffset:900
      }).addTo(kmGroup);
      // Label
      var icon=L.divIcon({
        className:'',
        html:'<div class="km-flag">'+m.label+'</div>',
        iconAnchor:[-10,10]
      });
      L.marker([m.lat,m.lon],{icon:icon,zIndexOffset:1000,interactive:false}).addTo(kmGroup);
    });
    if(res.markers.length>0){
      var lats=res.markers.map(m=>m.lat),lons=res.markers.map(m=>m.lon);
      map.fitBounds([[Math.min(...lats),Math.min(...lons)],[Math.max(...lats),Math.max(...lons)]]);
    }
    setStatus(res.msg);
  });
}

// ── Load Photos ────────────────────────────────────────────────────────────────
function loadPhotos(){
  photos=[]; selected.clear(); pinGroup.clearLayers(); pinLayers={};
  document.getElementById('gallery').innerHTML='';
  setStatus('Opening folder dialog...');
  showProgress(0,'Starting...');
  pywebview.api.load_photos().then(function(res){
    if(!res){hideProgress();setStatus('No response');return;}
    if(!res.ok){hideProgress();setStatus(res.msg);if(res.msg!=='Cancelled')alert(res.msg);return;}
  });
}

function addPhotoChunk(chunk){
  chunk.forEach(function(ph){
    photos.push(ph);
    addTile(ph);
    addPin(ph);
  });
  updateCounts();
}

function loadingDone(msg){
  hideProgress();
  setStatus(msg);
  if(photos.length>0&&document.querySelectorAll('.leaflet-overlay-pane path').length===0){
    var bounds=photos.filter(p=>p.lat).map(p=>[p.lat,p.lon]);
    if(bounds.length>0) map.fitBounds(bounds);
  }
}

// ── Progress ───────────────────────────────────────────────────────────────────
function setProgress(pct,msg){
  document.getElementById('progress-overlay').classList.add('visible');
  document.getElementById('progress-bar').style.width=pct+'%';
  document.getElementById('progress-msg').textContent=msg;
}
function showProgress(p,m){setProgress(p,m);}
function hideProgress(){document.getElementById('progress-overlay').classList.remove('visible');}

// ── Gallery tile ───────────────────────────────────────────────────────────────
function tileId(path){return 'tile-'+btoa(encodeURIComponent(path)).replace(/[^a-zA-Z0-9]/g,'');}

function addTile(ph){
  var g=document.getElementById('gallery');
  var div=document.createElement('div');
  div.className='thumb-tile'+(ph.has_gps?'':' no-gps')+(ph.inferred?' inferred':'');
  div.id=tileId(ph.path);
  div.dataset.path=ph.path;
  div.dataset.km=ph.km_label||'';
  div.dataset.kmval=ph.km_m||'';

  var img=document.createElement('img');
  img.className='thumb-img';
  if(ph.thumb) img.src='data:image/jpeg;base64,'+ph.thumb;

  var badge=document.createElement('div');
  badge.className='sel-badge';badge.textContent='✓';

  var cap=document.createElement('div');
  cap.className='thumb-cap';
  var kmHtml=ph.km_label
    ?'<span class="km">'+ph.km_label+'</span>'
      +(ph.dist_m?' <span style="color:#555;font-size:9px;">'+Math.round(ph.dist_m)+'m</span>':'')
      +(ph.inferred?' <span class="nogps">~time</span>':'')
    :'<span class="nogps">⚠ no GPS/time</span>';
  var dtHtml=ph.dt?'<span style="font-size:9px;color:#555;">'+ph.dt.replace('T',' ').substr(0,16)+'</span>':'';
  cap.innerHTML='<div class="fname" title="'+ph.name+'">'+ph.name+'</div>'+kmHtml+'<br>'+dtHtml;

  div.appendChild(img);div.appendChild(badge);div.appendChild(cap);

  // Click: select
  div.addEventListener('click',function(e){
    closeCtxMenu();
    var vis=visibleTiles();
    var idx=vis.indexOf(div);
    if(e.shiftKey&&_lastClickIdx!==undefined){
      var lo=Math.min(idx,_lastClickIdx),hi=Math.max(idx,_lastClickIdx);
      for(var i=lo;i<=hi;i++){var p=vis[i].dataset.path;selected.add(p);vis[i].classList.add('selected');updatePin(p);}
    } else if(e.ctrlKey||e.metaKey){
      toggleSel(ph.path);
    } else {
      var wasSel=selected.has(ph.path);
      clearSelUI();
      if(!wasSel) toggleSel(ph.path);
    }
    _lastClickIdx=idx;
    updateCounts();
  });

  // Right-click: context menu
  div.addEventListener('contextmenu',function(e){
    e.preventDefault();
    if(!selected.has(ph.path)){
      clearSelUI();
      selected.add(ph.path);
      div.classList.add('selected');
      updatePin(ph.path);
      updateCounts();
    }
    ctxKmLabel=ph.km_label||null;
    showCtxMenu(e.clientX,e.clientY,Array.from(selected));
  });

  // Hover → highlight pin
  div.addEventListener('mouseenter',function(){
    if(pinLayers[ph.path]&&pinLayers[ph.path]._icon)
      pinLayers[ph.path]._icon.querySelector('.photo-pin-wrap').classList.add('highlighted');
  });
  div.addEventListener('mouseleave',function(){
    if(highlighted!==ph.path&&pinLayers[ph.path]&&pinLayers[ph.path]._icon)
      pinLayers[ph.path]._icon.querySelector('.photo-pin-wrap').classList.remove('highlighted');
  });

  g.appendChild(div);
}

function visibleTiles(){
  return Array.from(document.querySelectorAll('.thumb-tile')).filter(t=>t.style.display!=='none');
}

// ── Map pin ────────────────────────────────────────────────────────────────────
function addPin(ph){
  if(!ph.lat||!ph.lon) return;
  var html='<div class="photo-pin-wrap'+(ph.inferred?' no-gps':'')+'">'
    +'<div class="photo-pin">'+(ph.thumb?'<img src="data:image/jpeg;base64,'+ph.thumb+'"/>':'')+'</div>'
    +'</div>';
  var icon=L.divIcon({className:'',html:html,iconSize:[40,40],iconAnchor:[20,20]});
  var mk=L.marker([ph.lat,ph.lon],{icon:icon}).addTo(pinGroup);
  mk.bindPopup(
    '<div class="popup-name">'+ph.name+'</div>'
    +(ph.km_label?'<div class="popup-km">'+ph.km_label+(ph.dist_m?' · '+Math.round(ph.dist_m)+'m':'')+'</div>':'')
    +(ph.dt?'<div class="popup-dt">'+ph.dt.replace('T',' ').substr(0,16)+'</div>':'')
    +(ph.thumb?'<img class="popup-img" src="data:image/jpeg;base64,'+ph.thumb+'"/>':'')
  );
  mk.on('click',function(){
    highlightTile(ph.path);
    if(!selected.has(ph.path)){selected.add(ph.path);updateTileUI(ph.path);updatePin(ph.path);updateCounts();}
  });
  mk.on('contextmenu',function(e){
    if(!selected.has(ph.path)){clearSelUI();selected.add(ph.path);updateTileUI(ph.path);updatePin(ph.path);updateCounts();}
    ctxKmLabel=ph.km_label||null;
    showCtxMenu(e.originalEvent.clientX,e.originalEvent.clientY,Array.from(selected));
  });
  pinLayers[ph.path]=mk;
}

function updatePin(path){
  var mk=pinLayers[path];
  if(!mk||!mk._icon) return;
  var w=mk._icon.querySelector('.photo-pin-wrap');
  if(w){w.classList.toggle('selected',selected.has(path));w.classList.toggle('highlighted',highlighted===path);}
}

// ── Selection ──────────────────────────────────────────────────────────────────
function toggleSel(path){
  if(selected.has(path)){selected.delete(path);}else{selected.add(path);}
  updateTileUI(path);updatePin(path);
}
function clearSelUI(){
  selected.forEach(function(p){updateTileUI(p);updatePin(p);});
  selected.clear();
}
function updateTileUI(path){
  var el=document.getElementById(tileId(path));
  if(el) el.classList.toggle('selected',selected.has(path));
}
function highlightTile(path){
  if(highlighted){
    var old=document.getElementById(tileId(highlighted));
    if(old)old.classList.remove('highlighted');
    updatePin(highlighted);
  }
  highlighted=path;
  var el=document.getElementById(tileId(path));
  if(el){el.classList.add('highlighted');el.scrollIntoView({behavior:'smooth',block:'nearest'});}
  updatePin(path);
}
function selectAll(){visibleTiles().forEach(function(t){selected.add(t.dataset.path);t.classList.add('selected');updatePin(t.dataset.path);});updateCounts();}
function deselectAll(){clearSelUI();updateCounts();}
function updateCounts(){
  var s=document.getElementById('sel-count');var t=document.getElementById('total-count');
  if(s)s.textContent=selected.size;if(t)t.textContent=visibleTiles().length;
}
function setStatus(msg){
  var sb=document.getElementById('status-bar');
  if(sb) sb.innerHTML='<span id="sel-count">'+selected.size+'</span> selected &nbsp;·&nbsp; <span id="total-count">'+visibleTiles().length+'</span> shown &nbsp;·&nbsp; '+msg;
}

// ── Filter ─────────────────────────────────────────────────────────────────────
function applyFilter(){
  filterKm=document.getElementById('filter-input').value.trim().toUpperCase();
  document.querySelectorAll('.thumb-tile').forEach(function(t){
    var show=!filterKm||t.dataset.km.toUpperCase().includes(filterKm);
    t.style.display=show?'':'none';
    var p=t.dataset.path;
    if(pinLayers[p]&&pinLayers[p]._icon) pinLayers[p]._icon.style.display=show?'':'none';
  });
  updateCounts();
}
function clearFilter(){document.getElementById('filter-input').value='';filterKm='';applyFilter();}

// ── Context menu ───────────────────────────────────────────────────────────────
function showCtxMenu(x,y,paths){
  ctxPaths=paths;
  var menu=document.getElementById('ctx-menu');
  var title=document.getElementById('ctx-title');
  title.textContent=paths.length+' photo'+(paths.length>1?'s':'')+' selected';
  // Reposition
  menu.style.left=x+'px'; menu.style.top=y+'px';
  menu.classList.add('visible');
  // Adjust if off screen
  var r=menu.getBoundingClientRect();
  if(r.right>window.innerWidth) menu.style.left=(x-r.width)+'px';
  if(r.bottom>window.innerHeight) menu.style.top=(y-r.height)+'px';
}
function closeCtxMenu(){document.getElementById('ctx-menu').classList.remove('visible');}
document.addEventListener('click',function(e){
  if(!e.target.closest('#ctx-menu')) closeCtxMenu();
});
document.addEventListener('keydown',function(e){if(e.key==='Escape') closeCtxMenu();});

function ctxOpenExplorer(){
  closeCtxMenu();
  pywebview.api.ctx_open_explorer(ctxPaths);
}
function ctxOpenFile(){
  closeCtxMenu();
  if(ctxPaths.length>0) pywebview.api.ctx_open_file(ctxPaths[0]);
}
function ctxCopyToKm(){
  closeCtxMenu();
  if(!ctxKmLabel){alert('No KM marker assigned to this photo.');return;}
  pywebview.api.get_km_folder(ctxKmLabel).then(function(folder){
    pywebview.api.ctx_copy(ctxPaths,folder).then(function(res){
      setStatus(res.ok?res.msg:'Error: '+res.msg);
    });
  });
}
function ctxMoveToKm(){
  closeCtxMenu();
  if(!ctxKmLabel){alert('No KM marker assigned to this photo.');return;}
  pywebview.api.get_km_folder(ctxKmLabel).then(function(folder){
    pywebview.api.ctx_move(ctxPaths,folder).then(function(res){
      setStatus(res.ok?res.msg:'Error: '+res.msg);
      if(res.ok){
        // Remove moved tiles from gallery
        ctxPaths.forEach(function(p){
          var el=document.getElementById(tileId(p));
          if(el) el.remove();
          selected.delete(p);
          if(pinLayers[p]){pinGroup.removeLayer(pinLayers[p]);delete pinLayers[p];}
        });
        updateCounts();
      }
    });
  });
}
function ctxCopyTo(){
  closeCtxMenu();
  pywebview.api.pick_folder().then(function(res){
    if(!res.ok) return;
    pywebview.api.ctx_copy(ctxPaths,res.folder).then(function(r){setStatus(r.ok?r.msg:'Error: '+r.msg);});
  });
}
function ctxMoveTo(){
  closeCtxMenu();
  pywebview.api.pick_folder().then(function(res){
    if(!res.ok) return;
    pywebview.api.ctx_move(ctxPaths,res.folder).then(function(r){
      setStatus(r.ok?r.msg:'Error: '+r.msg);
      if(r.ok){
        ctxPaths.forEach(function(p){
          var el=document.getElementById(tileId(p));if(el)el.remove();
          selected.delete(p);
          if(pinLayers[p]){pinGroup.removeLayer(pinLayers[p]);delete pinLayers[p];}
        });
        updateCounts();
      }
    });
  });
}
function ctxExclude(){
  closeCtxMenu();
  pywebview.api.ctx_exclude(ctxPaths).then(function(res){
    ctxPaths.forEach(function(p){
      var el=document.getElementById(tileId(p));if(el)el.remove();
      selected.delete(p);
      if(pinLayers[p]){pinGroup.removeLayer(pinLayers[p]);delete pinLayers[p];}
    });
    updateCounts();
    setStatus(res.msg);
  });
}
</script>
</body>
</html>"""

# ── Entry point ────────────────────────────────────────────────────────────────

def main():
    api=Api()
    window=webview.create_window(
        'Survey Photo Organizer',
        html=HTML,
        js_api=api,
        width=1440, height=880,
        min_size=(900,600),
        background_color='#0d0d0d',
    )
    api.set_window(window)
    webview.start(debug=False)

if __name__=='__main__':
    main()