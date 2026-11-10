"""
# services/dataset_service.py

## 核心功能
数据集质量分析与图片预览服务。
"""
import os
import base64
import glob
import io
import json
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import yaml
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from services.label_format import (
    is_rect_quad,
    label_type_name,
    parse_file,
    parse_row,
    polygon_area,
)
from services.voc_layout import (
    detect_voc_segments,
    iter_xml_files,
    parse_voc_xml,
    segment_entries,
)

# 预设颜色池（RGB）
_COLORS = [
    (255, 56, 56), (255, 157, 151), (255, 112, 31), (255, 178, 29),
    (207, 210, 49), (72, 249, 10), (146, 204, 23), (61, 219, 134),
    (26, 147, 52), (0, 212, 187), (44, 153, 168), (0, 194, 255),
    (52, 69, 147), (100, 115, 255), (0, 24, 236), (132, 56, 255),
    (82, 0, 133), (203, 56, 255), (255, 149, 200), (255, 55, 199),
]


class DatasetService:

    @staticmethod
    def _parse_yaml(yaml_path: str) -> Tuple[str, str, List[str]]:
        """解析 data.yaml，返回 (image_dir, label_dir, class_names)"""
        with open(yaml_path, 'r', encoding='utf-8') as f:
            cfg = yaml.safe_load(f)
        base = os.path.dirname(os.path.abspath(yaml_path))

        # 解析 path: 字段（可能是绝对路径或相对于 yaml 目录的路径）
        path_key = cfg.get('path', base)
        if not os.path.isabs(path_key):
            path_key = os.path.normpath(os.path.join(base, path_key))
        else:
            path_key = os.path.normpath(path_key)

        train_val_raw = cfg.get('train') or cfg.get('val') or ''

        def _resolve_image_dir(raw: str) -> str:
            """
            按优先级查找真实存在的图片目录：
            1. 绝对路径 / path_key 拼接（YOLOv8 标准）
            2. 直接从 yaml 所在目录拼接（处理 ../train/images 这类 Roboflow 路径）
            3. 去掉所有 ../，只保留末尾文件夹部分，在 yaml 目录内查找
            4. 以上都不存在时返回 path_key 拼接后的结果（保持原有行为）
            """
            if os.path.isabs(raw):
                return os.path.normpath(raw)

            # 候选 1：path_key + raw（标准 YOLOv8）
            c1 = os.path.normpath(os.path.join(path_key, raw))
            if os.path.isdir(c1):
                return c1

            # 候选 2：base + raw（处理 ../xxx 的 Roboflow 风格）
            c2 = os.path.normpath(os.path.join(base, raw))
            if os.path.isdir(c2):
                return c2

            # 候选 3：去掉所有 .. 和 . 分量，在 base 下查找剩余路径
            parts = [p for p in raw.replace('\\', '/').split('/') if p not in ('..', '.', '')]
            if parts:
                c3 = os.path.normpath(os.path.join(base, *parts))
                if os.path.isdir(c3):
                    return c3
                # 候选 4：仅取最末尾一个文件夹（如 images）的父目录
                c4 = os.path.normpath(os.path.join(base, *parts[:-1])) if len(parts) > 1 else base
                if os.path.isdir(c4):
                    return c4

            # 回退：返回 dirname(c1)
            return os.path.dirname(c1)

        if train_val_raw:
            image_dir = _resolve_image_dir(train_val_raw)
        else:
            image_dir = path_key

        label_dir = image_dir.replace('images', 'labels').replace('imgs', 'labels')
        class_names = cfg.get('names', [])
        if isinstance(class_names, dict):
            class_names = [class_names[k] for k in sorted(class_names.keys())]
        return image_dir, label_dir, class_names

    @staticmethod
    def _collect_images(image_dir: str) -> List[str]:
        exts = ('*.jpg', '*.jpeg', '*.png', '*.bmp', '*.webp')
        files = []
        for ext in exts:
            files.extend(glob.glob(os.path.join(image_dir, ext)))
            files.extend(glob.glob(os.path.join(image_dir, ext.upper())))
        return sorted(set(files))

    @staticmethod
    def _collect_labels(label_dir: str) -> List[str]:
        return sorted(glob.glob(os.path.join(label_dir, '*.txt')))

    @staticmethod
    def _has_any_txt(label_dir: str) -> bool:
        """目录内是否存在 .txt 标签（scandir 提前返回，避免大目录全量 glob）。"""
        try:
            with os.scandir(label_dir) as it:
                for entry in it:
                    if entry.is_file() and entry.name.lower().endswith('.txt'):
                        return True
        except OSError:
            return False
        return False

    @staticmethod
    def analyze(image_dir: str = '', label_dir: str = '', yaml_path: str = '') -> Dict:
        try:
            class_names: List[str] = []
            if yaml_path and os.path.isfile(yaml_path):
                image_dir_from_yaml, label_dir_from_yaml, class_names = DatasetService._parse_yaml(yaml_path)
                if not image_dir:
                    image_dir = image_dir_from_yaml
                if not label_dir:
                    label_dir = label_dir_from_yaml

            if not image_dir or not os.path.isdir(image_dir):
                return {'success': False, 'message': f'图片目录不存在: {image_dir}'}

            # ── Pascal VOC 布局：没有 YOLO txt 标签时，直接读取 annotations/xmls/*.xml ──
            label_dir_ok = bool(label_dir and os.path.isdir(label_dir))
            labels: List[str] = DatasetService._collect_labels(label_dir) if label_dir_ok else []
            if not labels:
                voc_segments = detect_voc_segments(image_dir)
                if voc_segments:
                    return DatasetService._analyze_voc(image_dir, voc_segments)

            images = DatasetService._collect_images(image_dir)
            image_stems = {Path(p).stem: p for p in images}

            label_stems: Dict[str, str] = {Path(p).stem: p for p in labels}

            # ── 一致性检查 ──
            matched = [s for s in image_stems if s in label_stems]
            orphan_images = [image_stems[s] for s in image_stems if s not in label_stems]
            orphan_labels = [label_stems[s] for s in label_stems if s not in image_stems]
            empty_labels = [p for p in labels if os.path.getsize(p) == 0]

            # ── 类别统计 ──
            class_counts: Dict[int, int] = {}
            bbox_areas: List[float] = []
            bbox_aspects: List[float] = []
            total_boxes = 0
            invalid_rows = 0
            rect_rows = 0
            polygon_rows = 0
            quad_rows = 0
            for lbl_path in labels:
                if os.path.getsize(lbl_path) == 0:
                    continue
                with open(lbl_path, 'r') as f:
                    for line in f:
                        if not line.strip():
                            continue
                        row = parse_row(line)
                        if row is None:
                            invalid_rows += 1
                            continue
                        cid = int(row['class_id'])
                        polygon = row['polygon']
                        if polygon:
                            polygon_rows += 1
                            if is_rect_quad(polygon):
                                quad_rows += 1
                            area = polygon_area(polygon)
                        else:
                            rect_rows += 1
                            area = row['w'] * row['h']
                        w, h = row['w'], row['h']
                        class_counts[cid] = class_counts.get(cid, 0) + 1
                        bbox_areas.append(area)
                        bbox_aspects.append(w / h if h > 0 else 0)
                        total_boxes += 1

            # ── 图片尺寸统计 ──
            widths, heights = [], []
            sample_paths = images[:min(200, len(images))]
            for p in sample_paths:
                try:
                    with Image.open(p) as img:
                        widths.append(img.width)
                        heights.append(img.height)
                except Exception:
                    pass

            class_dist = []
            for cid, cnt in sorted(class_counts.items()):
                name = class_names[cid] if cid < len(class_names) else f'class_{cid}'
                ratio = round(cnt / total_boxes, 4) if total_boxes > 0 else 0
                class_dist.append({'id': cid, 'name': name, 'count': cnt, 'ratio': ratio})

            return {
                'success': True,
                'summary': {
                    'total_images': len(images),
                    'total_labels': len(labels),
                    'matched_pairs': len(matched),
                    'orphan_images': len(orphan_images),
                    'orphan_labels': len(orphan_labels),
                    'empty_labels': len(empty_labels),
                    'total_boxes': total_boxes,
                    'num_classes': len(class_counts),
                    'invalid_rows': invalid_rows,
                    'rect_rows': rect_rows,
                    'polygon_rows': polygon_rows,
                    'obb_rows': quad_rows,
                    'label_type': label_type_name(rect_rows, polygon_rows, quad_rows),
                },
                'class_distribution': class_dist,
                'class_names': class_names,
                'image_dir': image_dir,
                'label_dir': label_dir,
                'orphan_image_paths': orphan_images[:50],
                'orphan_label_paths': orphan_labels[:50],
                'empty_label_paths': empty_labels[:50],
                'image_size_stats': {
                    'avg_width': int(np.mean(widths)) if widths else 0,
                    'avg_height': int(np.mean(heights)) if heights else 0,
                    'min_width': int(np.min(widths)) if widths else 0,
                    'max_width': int(np.max(widths)) if widths else 0,
                    'min_height': int(np.min(heights)) if heights else 0,
                    'max_height': int(np.max(heights)) if heights else 0,
                },
                'bbox_stats': {
                    'avg_area': float(np.mean(bbox_areas)) if bbox_areas else 0,
                    'avg_aspect': float(np.mean(bbox_aspects)) if bbox_aspects else 0,
                    'small_objects': sum(1 for a in bbox_areas if a < 0.005),
                    'large_objects': sum(1 for a in bbox_areas if a > 0.10),
                },
            }
        except Exception as e:
            return {'success': False, 'message': str(e)}

    @staticmethod
    def _analyze_voc(image_dir: str, segments: List[Dict]) -> Dict:
        """按 Pascal VOC XML 统计数据集质量（标签直接读 XML，不做转换）。"""
        entries: List[Dict] = []
        all_xml: List[str] = []
        orphan_labels: List[str] = []
        for seg in segments:
            seg_entries = segment_entries(seg)
            entries.extend(seg_entries)
            seg_stems = {Path(e['image_path']).stem for e in seg_entries}
            seg_xml = iter_xml_files(seg['xml_dir'])
            all_xml.extend(seg_xml)
            orphan_labels.extend(p for p in seg_xml if Path(p).stem not in seg_stems)

        parsed: Dict[str, Optional[Dict]] = {p: parse_voc_xml(p) for p in all_xml}
        class_names = sorted({obj['name']
                              for data in parsed.values() if data
                              for obj in data['objects'] if obj.get('name')})
        name2id = {name: idx for idx, name in enumerate(class_names)}

        images = [e['image_path'] for e in entries]
        class_counts: Dict[int, int] = {}
        bbox_areas: List[float] = []
        bbox_aspects: List[float] = []
        empty_labels: List[str] = []
        orphan_images: List[str] = []
        size_cache: Dict[str, tuple] = {}
        total_boxes = 0
        invalid_rows = 0
        matched_pairs = 0

        def _dims(data: Dict, image_path: str):
            if data.get('width') and data.get('height'):
                return data['width'], data['height']
            if image_path not in size_cache:
                try:
                    with Image.open(image_path) as im:
                        size_cache[image_path] = im.size
                except Exception:
                    size_cache[image_path] = (0, 0)
            return size_cache[image_path]

        for entry in entries:
            xml_path = entry['xml_path']
            if not xml_path:
                orphan_images.append(entry['image_path'])
                continue
            matched_pairs += 1
            data = parsed.get(xml_path)
            if data is None:
                invalid_rows += 1
                continue
            if not data['objects']:
                empty_labels.append(xml_path)
                continue
            W, H = _dims(data, entry['image_path'])
            if W <= 0 or H <= 0:
                continue
            for obj in data['objects']:
                w = (obj['xmax'] - obj['xmin']) / W
                h = (obj['ymax'] - obj['ymin']) / H
                if w <= 0 or h <= 0:
                    invalid_rows += 1
                    continue
                cid = name2id.get(obj['name'])
                if cid is None:
                    continue
                class_counts[cid] = class_counts.get(cid, 0) + 1
                bbox_areas.append(w * h)
                bbox_aspects.append(w / h if h > 0 else 0)
                total_boxes += 1

        widths, heights = [], []
        for p in images[:min(200, len(images))]:
            try:
                with Image.open(p) as img:
                    widths.append(img.width)
                    heights.append(img.height)
            except Exception:
                pass

        class_dist = []
        for cid, cnt in sorted(class_counts.items()):
            name = class_names[cid] if cid < len(class_names) else f'class_{cid}'
            ratio = round(cnt / total_boxes, 4) if total_boxes > 0 else 0
            class_dist.append({'id': cid, 'name': name, 'count': cnt, 'ratio': ratio})

        return {
            'success': True,
            'summary': {
                'total_images': len(images),
                'total_labels': len(all_xml),
                'matched_pairs': matched_pairs,
                'orphan_images': len(orphan_images),
                'orphan_labels': len(orphan_labels),
                'empty_labels': len(empty_labels),
                'total_boxes': total_boxes,
                'num_classes': len(class_counts),
                'invalid_rows': invalid_rows,
                'rect_rows': total_boxes,
                'polygon_rows': 0,
                'obb_rows': 0,
                'label_type': label_type_name(total_boxes, 0, 0) if total_boxes else 'none',
            },
            'class_distribution': class_dist,
            'class_names': class_names,
            # 单 split 时返回 xml 目录；多 split 时返回输入目录（下游会自动识别）
            'image_dir': image_dir,
            'label_dir': segments[0]['xml_dir'] if len(segments) == 1 else image_dir,
            'label_format': 'voc',
            'voc_segments': [
                {'split': seg['split'], 'image_dir': seg['image_dir'], 'xml_dir': seg['xml_dir']}
                for seg in segments
            ],
            'orphan_image_paths': orphan_images[:50],
            'orphan_label_paths': orphan_labels[:50],
            'empty_label_paths': empty_labels[:50],
            'image_size_stats': {
                'avg_width': int(np.mean(widths)) if widths else 0,
                'avg_height': int(np.mean(heights)) if heights else 0,
                'min_width': int(np.min(widths)) if widths else 0,
                'max_width': int(np.max(widths)) if widths else 0,
                'min_height': int(np.min(heights)) if heights else 0,
                'max_height': int(np.max(heights)) if heights else 0,
            },
            'bbox_stats': {
                'avg_area': float(np.mean(bbox_areas)) if bbox_areas else 0,
                'avg_aspect': float(np.mean(bbox_aspects)) if bbox_aspects else 0,
                'small_objects': sum(1 for a in bbox_areas if a < 0.005),
                'large_objects': sum(1 for a in bbox_areas if a > 0.10),
            },
        }

    @staticmethod
    def list_images(image_dir: str, label_dir: str = '', filter: str = 'all',
                    page: int = 0, page_size: int = 0,
                    class_filter: Optional[int] = None) -> Dict:
        try:
            if not os.path.isdir(image_dir):
                return {'success': False, 'message': f'目录不存在: {image_dir}'}
            images = DatasetService._collect_images(image_dir)
            label_dir_valid = bool(label_dir and os.path.isdir(label_dir)
                                   and DatasetService._has_any_txt(label_dir))

            # ── Pascal VOC 布局（无 YOLO txt 时直接读 XML）──
            if not label_dir_valid:
                voc_segments = detect_voc_segments(image_dir)
                if voc_segments:
                    return DatasetService._list_voc_images(
                        voc_segments, filter, page, page_size, class_filter)

            count_all = len(images)
            count_labeled = 0
            count_unlabeled = 0
            class_counts: Dict[int, int] = {}
            items = []
            for p in images:
                stem = Path(p).stem
                label_path = ''
                box_count = 0
                has_label = False
                class_ids: set = set()
                if label_dir_valid:
                    candidate = os.path.join(label_dir, stem + '.txt')
                    if os.path.isfile(candidate):
                        has_label = True
                        label_path = candidate
                        try:
                            with open(candidate, 'r') as f:
                                for line in f:
                                    parts = line.strip().split()
                                    if len(parts) >= 5:
                                        try:
                                            cls_idx = int(parts[0])
                                            class_ids.add(cls_idx)
                                            box_count += 1
                                        except ValueError:
                                            pass
                        except Exception:
                            pass
                if has_label:
                    count_labeled += 1
                    for cls_idx in class_ids:
                        class_counts[cls_idx] = class_counts.get(cls_idx, 0) + 1
                else:
                    count_unlabeled += 1
                # 根据 filter 参数过滤
                if filter == 'with_label' and not has_label:
                    continue
                if filter == 'no_label' and has_label:
                    continue
                # 按类别过滤：只保留含指定类别的图片
                if class_filter is not None and class_filter not in class_ids:
                    continue
                items.append({
                    'image_path': p,
                    'label_path': label_path,
                    'has_label': has_label,
                    'filename': os.path.basename(p),
                    'box_count': box_count,
                })
            total = len(items)
            if page_size > 0:
                start = page * page_size
                items = items[start:start + page_size]
            return {'success': True, 'images': items, 'total': total,
                    'page': page, 'page_size': page_size,
                    'counts': {'all': count_all, 'labeled': count_labeled,
                               'unlabeled': count_unlabeled, 'class_counts': class_counts}}
        except Exception as e:
            return {'success': False, 'message': str(e)}

    @staticmethod
    def _list_voc_images(segments: List[Dict], filter: str, page: int, page_size: int,
                         class_filter: Optional[int]) -> Dict:
        """列出 Pascal VOC 数据集的图片（label_path 指向 XML）。"""
        try:
            entries: List[Dict] = []
            all_xml: List[str] = []
            for seg in segments:
                seg_entries = segment_entries(seg)
                entries.extend(seg_entries)
                all_xml.extend(e['xml_path'] for e in seg_entries if e['xml_path'])

            parsed: Dict[str, Optional[Dict]] = {p: parse_voc_xml(p) for p in all_xml}
            class_names = sorted({obj['name']
                                  for data in parsed.values() if data
                                  for obj in data['objects'] if obj.get('name')})
            name2id = {name: idx for idx, name in enumerate(class_names)}

            count_all = len(entries)
            count_labeled = 0
            count_unlabeled = 0
            class_counts: Dict[int, int] = {}
            items = []
            for entry in entries:
                image_path = entry['image_path']
                xml_path = entry['xml_path']
                data = parsed.get(xml_path) if xml_path else None
                has_label = bool(xml_path) and data is not None
                box_count = len(data['objects']) if data else 0
                class_ids = set()
                for obj in (data['objects'] if data else []):
                    cid = name2id.get(obj['name'])
                    if cid is not None:
                        class_ids.add(cid)

                if has_label:
                    count_labeled += 1
                    for cid in class_ids:
                        class_counts[cid] = class_counts.get(cid, 0) + 1
                else:
                    count_unlabeled += 1

                if filter == 'with_label' and not has_label:
                    continue
                if filter == 'no_label' and has_label:
                    continue
                if class_filter is not None and class_filter not in class_ids:
                    continue
                items.append({
                    'image_path': image_path,
                    'label_path': xml_path,
                    'has_label': has_label,
                    'filename': os.path.basename(image_path),
                    'box_count': box_count,
                })

            total = len(items)
            if page_size > 0:
                start = page * page_size
                items = items[start:start + page_size]
            return {'success': True, 'images': items, 'total': total,
                    'page': page, 'page_size': page_size,
                    'label_format': 'voc',
                    'class_names': class_names,
                    'counts': {'all': count_all, 'labeled': count_labeled,
                               'unlabeled': count_unlabeled, 'class_counts': class_counts}}
        except Exception as e:
            return {'success': False, 'message': str(e)}

    @staticmethod
    def parse_yaml(yaml_path: str) -> Dict:
        """快速解析 data.yaml，返回图片目录、标签目录和类别名列表（不扫描文件）"""
        try:
            if not os.path.isfile(yaml_path):
                return {'success': False, 'message': f'文件不存在: {yaml_path}'}
            image_dir, label_dir, class_names = DatasetService._parse_yaml(yaml_path)
            return {
                'success': True,
                'image_dir': image_dir,
                'label_dir': label_dir,
                'class_names': class_names,
            }
        except Exception as e:
            return {'success': False, 'message': str(e)}

    @staticmethod
    def bbox_histogram(label_dir: str, image_dir: str = '') -> Dict:
        """返回标注框面积分布直方图和宽高比分布直方图数据（YOLO txt 或 VOC xml）。"""
        try:
            if not os.path.isdir(label_dir) and not image_dir:
                return {'success': False, 'message': f'目录不存在: {label_dir}'}

            areas: list = []
            aspects: list = []
            labels = glob.glob(os.path.join(label_dir, '*.txt')) if os.path.isdir(label_dir) else []

            if not labels:
                # Pascal VOC：直接解析 XML
                xml_files = iter_xml_files(label_dir) if os.path.isdir(label_dir) else []
                if not xml_files and image_dir:
                    xml_files = [p for seg in detect_voc_segments(image_dir)
                                 for p in iter_xml_files(seg['xml_dir'])]
                for xml_path in xml_files:
                    data = parse_voc_xml(xml_path)
                    if not data:
                        continue
                    W, H = int(data.get('width') or 0), int(data.get('height') or 0)
                    if W <= 0 or H <= 0:
                        continue
                    for obj in data['objects']:
                        w = (obj['xmax'] - obj['xmin']) / W
                        h = (obj['ymax'] - obj['ymin']) / H
                        if w <= 0 or h <= 0:
                            continue
                        areas.append(w * h)
                        aspects.append(w / h if h > 0 else 0)
            else:
                for lbl_path in labels:
                    if os.path.getsize(lbl_path) == 0:
                        continue
                    for row in parse_file(lbl_path):
                        polygon = row['polygon']
                        area = polygon_area(polygon) if polygon else row['w'] * row['h']
                        w, h = row['w'], row['h']
                        areas.append(area)
                        aspects.append(w / h if h > 0 else 0)

            if not areas:
                return {'success': True, 'area_histogram': [], 'aspect_histogram': [], 'total_boxes': 0}

            # 面积分布（占图片面积的百分比区间）
            area_buckets = [
                (0,      0.001, '< 0.1%'),
                (0.001,  0.005, '0.1–0.5%'),
                (0.005,  0.01,  '0.5–1%'),
                (0.01,   0.05,  '1–5%'),
                (0.05,   0.10,  '5–10%'),
                (0.10,   0.25,  '10–25%'),
                (0.25,   1.0,   '> 25%'),
            ]
            total = len(areas)
            area_hist = []
            for lo, hi, label in area_buckets:
                count = sum(1 for a in areas if lo <= a < hi)
                area_hist.append({'range': label, 'count': count, 'ratio': round(count / total, 4)})

            # 宽高比分布
            aspect_buckets = [
                (0,    0.25, '< 0.25'),
                (0.25, 0.5,  '0.25–0.5'),
                (0.5,  1.0,  '0.5–1.0'),
                (1.0,  2.0,  '1.0–2.0'),
                (2.0,  4.0,  '2.0–4.0'),
                (4.0,  float('inf'), '> 4.0'),
            ]
            aspect_hist = []
            for lo, hi, label in aspect_buckets:
                count = sum(1 for a in aspects if lo <= a < hi)
                aspect_hist.append({'range': label, 'count': count, 'ratio': round(count / total, 4)})

            return {
                'success': True,
                'area_histogram': area_hist,
                'aspect_histogram': aspect_hist,
                'total_boxes': total,
            }
        except Exception as e:
            return {'success': False, 'message': str(e)}

    @staticmethod
    def preview_image(image_path: str, label_path: str = '', class_names: List[str] = None) -> Dict:
        try:
            if not os.path.isfile(image_path):
                return {'success': False, 'message': f'图片不存在: {image_path}'}

            img = Image.open(image_path).convert('RGBA')
            W, H = img.size

            if label_path and os.path.isfile(label_path) and label_path.lower().endswith('.xml'):
                # Pascal VOC：直接按 XML 的 bndbox 画框
                data = parse_voc_xml(label_path)
                if data:
                    draw = ImageDraw.Draw(img)
                    sx = W / data['width'] if data.get('width') else 1
                    sy = H / data['height'] if data.get('height') else 1
                    for obj in data['objects']:
                        name = obj['name']
                        cid = (class_names.index(name)
                               if isinstance(class_names, list) and name in class_names else 0)
                        color = _COLORS[cid % len(_COLORS)]
                        x1, y1 = int(obj['xmin'] * sx), int(obj['ymin'] * sy)
                        x2, y2 = int(obj['xmax'] * sx), int(obj['ymax'] * sy)
                        draw.rectangle([x1, y1, x2, y2], outline=color, width=2)
                        text = name or str(cid)
                        draw.rectangle([x1, max(0, y1 - 16), x1 + len(text) * 7 + 4, y1], fill=color)
                        draw.text((x1 + 2, max(0, y1 - 15)), text, fill=(255, 255, 255))
            elif label_path and os.path.isfile(label_path):
                # 分离绘制层，以便 mask 半透明叠加
                overlay = Image.new('RGBA', (W, H), (0, 0, 0, 0))
                overlay_draw = ImageDraw.Draw(overlay)
                draw = ImageDraw.Draw(img)

                with open(label_path, 'r') as f:
                    for line in f:
                        row = parse_row(line)
                        if row is None:
                            continue
                        cid = int(row['class_id'])
                        color = _COLORS[cid % len(_COLORS)]
                        name = (class_names or [])[cid] if class_names and cid < len(class_names) else str(cid)
                        polygon = row['polygon']

                        if polygon:
                            poly = [(int(x * W), int(y * H)) for x, y in polygon]
                            if is_rect_quad(polygon):
                                # 旋转框：只画轮廓（不填充），与分割视觉上区分
                                overlay_draw.line(poly + [poly[0]], fill=(*color, 255), width=2)
                                # 4 个角点标出顶点方向
                                for px, py in poly:
                                    overlay_draw.ellipse([px - 3, py - 3, px + 3, py + 3],
                                                         fill=(*color, 255))
                            else:
                                # 分割：半透明填充 + 轮廓
                                overlay_draw.polygon(poly, fill=(*color, 80))
                                overlay_draw.line(poly + [poly[0]], fill=(*color, 230), width=2)
                            xs = [p[0] for p in poly]
                            ys = [p[1] for p in poly]
                            x1, y1 = min(xs), min(ys)
                        else:
                            # 检测格式：cx cy w h
                            x1 = int((row['cx'] - row['w'] / 2) * W)
                            y1 = int((row['cy'] - row['h'] / 2) * H)
                            x2 = int((row['cx'] + row['w'] / 2) * W)
                            y2 = int((row['cy'] + row['h'] / 2) * H)
                            draw.rectangle([x1, y1, x2, y2], outline=color, width=2)

                        # 类别标签
                        draw.rectangle([x1, y1 - 16, x1 + len(name) * 7 + 4, y1], fill=color)
                        draw.text((x1 + 2, y1 - 15), name, fill=(255, 255, 255))

                # 将 overlay（mask层）合并到原图
                img = Image.alpha_composite(img, overlay)

            img = img.convert('RGB')

            # 限制预览尺寸
            max_dim = 1280
            if max(W, H) > max_dim:
                ratio = max_dim / max(W, H)
                img = img.resize((int(W * ratio), int(H * ratio)), Image.LANCZOS)

            buf = io.BytesIO()
            img.save(buf, format='JPEG', quality=85)
            b64 = base64.b64encode(buf.getvalue()).decode('utf-8')
            return {'success': True, 'image_b64': b64, 'width': img.width, 'height': img.height}
        except Exception as e:
            return {'success': False, 'message': str(e)}
