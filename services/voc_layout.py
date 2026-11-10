"""Pascal VOC（LabelImg）数据集布局识别与 XML 解析。

支持的常见布局（传入任一层级目录都能识别）：
  root/{train,val,test}/images/*.jpg + root/{split}/annotations/xmls/*.xml
  root/{train,val,test}/images/*.jpg + root/{split}/annotations/*.xml
  root/images/*.jpg                 + root/annotations/*.xml
  VOCdevkit/JPEGImages/*.jpg        + VOCdevkit/Annotations/*.xml

本模块只做「识别 + 解析」，不做格式转换，供 dataset_service / annotation_service 复用。
"""
import os
import threading
import time
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional, Tuple

IMAGE_EXTS = ('.jpg', '.jpeg', '.png', '.bmp', '.webp', '.tif', '.tiff')
_IMAGE_DIR_NAMES = ('images', 'image', 'imgs', 'img', 'jpegimages', 'jpgs')
_XML_DIR_NAMES = ('annotations', 'Annotations', 'ANNOTATIONS', 'xmls', 'XMLs', 'xml', 'XML')
_SKIP_DIRS = ('annotations', 'labels', '.git', '__pycache__', 'node_modules')

# XML 解析结果缓存（key = 绝对路径，value = ((mtime_ns, size), checked_at, parsed)）。
# 视觉化页翻页/过滤会重复请求，命中缓存可避免反复解析上千个 XML。
_XML_CACHE: Dict[str, tuple] = {}
_XML_CACHE_LOCK = threading.Lock()
_XML_CACHE_LIMIT = 40000
_XML_CACHE_FRESH_SECONDS = 2.0   # 2 秒内不再重复 stat

# 目录条目短 TTL 缓存（scandir 结果，含文件/目录分类），避免每次翻页都重新扫描上万个名字。
_ENTRY_CACHE: Dict[str, tuple] = {}
_ENTRY_CACHE_TTL = 2.0
_ENTRY_CACHE_LIMIT = 5000

Entries = Tuple[List[str], set, set]   # (排序后的名字, 目录名集合, 文件名集合)


def _cached_entries(directory: str) -> Optional[Entries]:
    """带 2 秒 TTL 的目录扫描结果：(names, dirs, files)。失败返回 None。

    用 scandir 区分文件/目录，避免对每个条目额外 stat（大目录下是主要耗时来源）。
    """
    key = os.path.normcase(os.path.abspath(directory))
    now = time.time()
    hit = _ENTRY_CACHE.get(key)
    if hit is not None and now - hit[0] < _ENTRY_CACHE_TTL:
        return hit[1]

    names: List[str] = []
    dirs: set = set()
    files: set = set()
    try:
        with os.scandir(directory) as it:
            for entry in it:
                names.append(entry.name)
                try:
                    if entry.is_dir(follow_symlinks=False):
                        dirs.add(entry.name)
                    else:
                        files.add(entry.name)
                except OSError:
                    files.add(entry.name)
    except OSError:
        return None

    names.sort()
    value = (names, dirs, files)
    if len(_ENTRY_CACHE) >= _ENTRY_CACHE_LIMIT:
        _ENTRY_CACHE.clear()
    _ENTRY_CACHE[key] = (now, value)
    return value


def is_image_file(name: str) -> bool:
    return os.path.splitext(name)[1].lower() in IMAGE_EXTS


def has_images(directory: str) -> bool:
    entries = _cached_entries(directory)
    if not entries:
        return False
    names, _dirs, files = entries
    return any(is_image_file(n) and n in files for n in names)


def _has_xml(directory: str) -> bool:
    entries = _cached_entries(directory)
    if not entries:
        return False
    names, _dirs, files = entries
    return any(n.lower().endswith('.xml') and n in files for n in names)


def find_xml_dir(image_dir: str) -> str:
    """给定图片目录，返回存放 XML 标注的目录；找不到返回空串。

    也支持 LabelImg 默认的「图片与 XML 同目录」布局。
    """
    base_dir = os.path.normpath(image_dir)
    bases = [base_dir]
    if os.path.basename(base_dir).lower() in _IMAGE_DIR_NAMES:
        bases.append(os.path.dirname(base_dir))

    for base in bases:
        for name in _XML_DIR_NAMES:
            for cand in (os.path.join(base, name), os.path.join(base, name, 'xmls')):
                if os.path.isdir(cand) and _has_xml(cand):
                    return cand
    # 图片目录内直接放 XML（LabelImg 默认保存方式）
    if _has_xml(base_dir):
        return base_dir
    return ''


def iter_xml_files(xml_dir: str) -> List[str]:
    """递归列出目录内所有 xml（按路径排序）。"""
    if not xml_dir or not os.path.isdir(xml_dir):
        return []
    files: List[str] = []
    stack: List[str] = [os.path.normpath(xml_dir)]
    while stack:
        current = stack.pop()
        entries = _cached_entries(current)
        if not entries:
            continue
        names, dirs, _files = entries
        for name in names:
            if name.lower().endswith('.xml'):
                files.append(os.path.join(current, name))
            elif name in dirs:
                stack.append(os.path.join(current, name))
    return sorted(files)


def detect_voc_segments(root: str, max_depth: int = 4) -> List[Dict]:
    """在 root 下寻找 Pascal VOC 结构，返回 [{'split','image_dir','xml_dir'}]。

    没有匹配到任何「图片目录 + XML 目录」组合时返回空列表。
    """
    root = os.path.normpath(root)
    if not os.path.isdir(root):
        return []

    segments: List[Dict] = []
    seen_xml = set()
    queue: List[Tuple[str, int]] = [(root, 0)]
    while queue:
        current, depth = queue.pop(0)
        if has_images(current):
            xml_dir = find_xml_dir(current)
            if xml_dir:
                key = os.path.normcase(os.path.normpath(xml_dir))
                if key not in seen_xml:
                    seen_xml.add(key)
                    rel = os.path.relpath(current, root)
                    split = '' if rel == '.' else rel.replace('\\', '/')
                    base_name = os.path.basename(current).lower()
                    if base_name in _IMAGE_DIR_NAMES and split.lower().endswith(base_name):
                        split = split[:-len(base_name)].rstrip('/')
                    segments.append({
                        'split': split,
                        'image_dir': current,
                        'xml_dir': xml_dir,
                    })
                continue
        if depth >= max_depth:
            continue
        entries = _cached_entries(current)
        if not entries:
            continue
        names, dirs, _files = entries
        for child in names:
            if child not in dirs or child.lower() in _SKIP_DIRS or child.startswith('.'):
                continue
            queue.append((os.path.join(current, child), depth + 1))

    segments.sort(key=lambda s: s['split'])
    return segments


def parse_voc_xml(path: str) -> Optional[Dict]:
    """解析单个 VOC XML（带 mtime+size 缓存，2 秒内不重复 stat）。

    返回 {'width', 'height', 'objects': [{'name','xmin','ymin','xmax','ymax'}]}；
    解析失败返回 None（size 缺失时 width/height 为 0，由调用方兜底）。
    """
    key = os.path.normcase(os.path.abspath(path))
    now = time.time()
    with _XML_CACHE_LOCK:
        cached = _XML_CACHE.get(key)
    # 刚校验过且未过期：直接返回，避免上千次 stat
    if cached is not None and now - cached[1] < _XML_CACHE_FRESH_SECONDS:
        return cached[2]

    try:
        stat = os.stat(path)
    except OSError:
        return None

    stamp = (stat.st_mtime_ns, stat.st_size)
    if cached is not None and cached[0] == stamp:
        with _XML_CACHE_LOCK:
            _XML_CACHE[key] = (stamp, now, cached[2])
        return cached[2]

    data = _parse_voc_xml_file(path)
    try:
        with _XML_CACHE_LOCK:
            if len(_XML_CACHE) >= _XML_CACHE_LIMIT:
                _XML_CACHE.clear()
            _XML_CACHE[key] = (stamp, now, data)
    except Exception:
        pass
    return data


def _parse_voc_xml_file(path: str) -> Optional[Dict]:
    try:
        root = ET.parse(path).getroot()
    except Exception:
        return None

    width = height = 0
    size = root.find('size')
    if size is not None:
        try:
            width = int(float(size.findtext('width') or 0))
            height = int(float(size.findtext('height') or 0))
        except (TypeError, ValueError):
            width = height = 0

    objects: List[Dict] = []
    for obj in root.findall('object'):
        box = obj.find('bndbox')
        if box is None:
            continue
        try:
            x1 = float(box.findtext('xmin') or 0)
            y1 = float(box.findtext('ymin') or 0)
            x2 = float(box.findtext('xmax') or 0)
            y2 = float(box.findtext('ymax') or 0)
        except (TypeError, ValueError):
            continue
        objects.append({
            'name': (obj.findtext('name') or '').strip(),
            'xmin': x1, 'ymin': y1, 'xmax': x2, 'ymax': y2,
        })

    return {'width': width, 'height': height, 'objects': objects}


def segment_entries(segment: Dict) -> List[Dict]:
    """展开一个 split：返回 [{'image_path','xml_path'}]（xml_path 可能为空）。"""
    xml_by_stem: Dict[str, str] = {}
    for path in iter_xml_files(segment.get('xml_dir', '')):
        xml_by_stem.setdefault(os.path.splitext(os.path.basename(path))[0], path)

    entries: List[Dict] = []
    image_dir = segment.get('image_dir', '')
    if not image_dir:
        return entries
    listing = _cached_entries(image_dir)
    if not listing:
        return entries
    names, dirs, _files = listing
    for name in names:
        if not is_image_file(name) or name in dirs:
            continue
        stem = os.path.splitext(name)[0]
        entries.append({'image_path': os.path.join(image_dir, name),
                        'xml_path': xml_by_stem.get(stem, '')})
    return entries
