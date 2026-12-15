import os
import cv2
import numpy as np
from PIL import Image
import torch
import folder_paths

from scripts.reactor_faceswap import get_models
from scripts.reactor_swapper import (
    analyze_faces,
    half_det_size,
    getFaceSwapModel,
)

from scripts.reactor_logger import logger


def parse_indices(index_str: str) -> list[int]:
    indices = []
    for part in index_str.split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            indices.append(int(part))
    return indices or [0]


def detect_faces_with_fallback(img_bgr: np.ndarray, det_size=(640, 640)):
    faces = analyze_faces(img_bgr, det_size=det_size)
    if not faces:
        faces = analyze_faces(img_bgr, det_size=half_det_size(det_size))
    # Сортировка слева направо (как дефолтный left-right в ReActor)
    return sorted(faces, key=lambda f: f.bbox[0]) if faces else []


def compute_upscaled_inverse_matrix(
    M: np.ndarray,
    orig_size: tuple[int, int],
    up_size: tuple[int, int],
) -> np.ndarray:
    orig_w, orig_h = orig_size
    up_w, up_h = up_size

    sx = up_w / float(orig_w)
    sy = up_h / float(orig_h)

    M_up = M.astype(np.float64).copy()
    M_up[0, :] *= sx
    M_up[1, :] *= sy
    M_up[0, 2] += 0.5 * (sx - 1.0)
    M_up[1, 2] += 0.5 * (sy - 1.0)

    return cv2.invertAffineTransform(M_up)


def match_color_lab(upscaled_rgb: np.ndarray, ref_rgb: np.ndarray) -> np.ndarray:
    up_lab = cv2.cvtColor(upscaled_rgb, cv2.COLOR_RGB2LAB).astype(np.float32)
    ref_lab = cv2.cvtColor(ref_rgb, cv2.COLOR_RGB2LAB).astype(np.float32)

    up_mean, up_std = cv2.meanStdDev(up_lab)
    ref_mean, ref_std = cv2.meanStdDev(ref_lab)

    up_mean = up_mean.reshape(1, 1, 3)
    up_std = np.maximum(up_std.reshape(1, 1, 3), 1e-5)
    ref_mean = ref_mean.reshape(1, 1, 3)
    ref_std = ref_std.reshape(1, 1, 3)

    matched = (up_lab - up_mean) * (ref_std / up_std) + ref_mean
    matched = np.clip(matched, 0, 255).astype(np.uint8)
    return cv2.cvtColor(matched, cv2.COLOR_LAB2RGB)


def match_sharpness_and_grain(
    warped_face: np.ndarray,
    target_rgb: np.ndarray,
    warped_mask: np.ndarray,
    sharpness_match: float = 0.5,
    grain_match: float = 0.5,
    seed: int = 0,
    sigma_hp: float = 1,
) -> np.ndarray:
    if sharpness_match <= 0.0 and grain_match <= 0.0:
        return warped_face

    mask_2d = warped_mask[..., 0] if warped_mask.ndim == 3 else warped_mask
    ys, xs = np.where(mask_2d > 0.01)
    if ys.size < 64:
        return warped_face

    h, w = target_rgb.shape[:2]
    pad = 16
    y0, y1 = max(0, int(ys.min()) - pad), min(h, int(ys.max()) + pad + 1)
    x0, x1 = max(0, int(xs.min()) - pad), min(w, int(xs.max()) + pad + 1)

    roi_face = warped_face[y0:y1, x0:x1]
    roi_target = target_rgb[y0:y1, x0:x1]
    roi_valid = mask_2d[y0:y1, x0:x1] > 0.5
    if np.count_nonzero(roi_valid) < 64:
        return warped_face

    face_f = roi_face.astype(np.float32)

    gray_face_u8 = cv2.cvtColor(roi_face, cv2.COLOR_RGB2GRAY)
    gray_target_u8 = cv2.cvtColor(roi_target, cv2.COLOR_RGB2GRAY)

    # 1. Подгонка резкости (ослабляем только избыточную резкость апскейлера)
    if sharpness_match > 0.0:
        clean_face = cv2.medianBlur(gray_face_u8, 3).astype(np.float32)
        clean_target = cv2.medianBlur(gray_target_u8, 3).astype(np.float32)

        # sigma_hp = 1.0
        hp_face = clean_face - cv2.GaussianBlur(clean_face, (0, 0), sigmaX=sigma_hp)
        hp_target = clean_target - cv2.GaussianBlur(clean_target, (0, 0), sigmaX=sigma_hp)

        std_face = float(np.std(hp_face[roi_valid]))
        std_target = float(np.std(hp_target[roi_valid]))

        if std_face > std_target and std_face > 1e-4:
            ratio = std_target / std_face
            scale = 1.0 - sharpness_match * (1.0 - ratio)
            low_rgb = cv2.GaussianBlur(face_f, (0, 0), sigmaX=sigma_hp)
            face_f = low_rgb + (face_f - low_rgb) * scale
        
        print(f"std_face={std_face:.2f}, std_target={std_target:.2f}")

    # 1. Подгонка резкости
    # if sharpness_match > 0.0 and sigma_hp > 0.0:
    #     # Замеряем реальную микрорезкость через Лапласиан (без medianBlur)
    #     lap_face = cv2.Laplacian(gray_face_u8, cv2.CV_32F, ksize=3)
    #     lap_target = cv2.Laplacian(gray_target_u8, cv2.CV_32F, ksize=3)

    #     # Берём 90-й перцентиль модуля: ловит резкие границы, но устойчив к одиночным выбросам
    #     sharp_face = float(np.percentile(np.abs(lap_face[roi_valid]), 90))
    #     sharp_target = float(np.percentile(np.abs(lap_target[roi_valid]), 90))

    #     if sharp_face > sharp_target and sharp_face > 1e-4:
    #         ratio = sharp_target / sharp_face
    #         # Чем выше sharpness_match, тем сильнее гасим избыточную резкость
    #         blend = sharpness_match * (1.0 - ratio)
    #         blurred = cv2.GaussianBlur(face_f, (0, 0), sigmaX=sigma_hp)
    #         face_f = face_f * (1.0 - blend) + blurred * blend

    # 2. Подгонка зерна (досыпаем только если исходник шумнее апскейленного лица)
    if grain_match > 0.0:
        # Пересчитываем яркость после возможного смягчения резкости
        face_u8_now = np.clip(face_f, 0, 255).astype(np.uint8)
        gray_face_now = cv2.cvtColor(face_u8_now, cv2.COLOR_RGB2GRAY)

        res_face = gray_face_now.astype(np.float32) - cv2.medianBlur(gray_face_now, 3).astype(np.float32)
        res_target = gray_target_u8.astype(np.float32) - cv2.medianBlur(gray_target_u8, 3).astype(np.float32)

        sigma_face = 1.4826 * float(np.median(np.abs(res_face[roi_valid])))
        sigma_target = 1.4826 * float(np.median(np.abs(res_target[roi_valid])))

        if sigma_target > sigma_face:
            delta_sigma = float(np.sqrt(max(sigma_target**2 - sigma_face**2, 0.0))) * grain_match
            if delta_sigma > 0.15:
                rng = np.random.default_rng(seed)
                rh, rw = face_f.shape[:2]

                # 85% яркостного зерна + 15% цветового
                luma_noise = rng.normal(0.0, delta_sigma, (rh, rw, 1)).astype(np.float32)
                chroma_noise = rng.normal(0.0, delta_sigma * 0.25, (rh, rw, 3)).astype(np.float32)
                grain = luma_noise * 0.85 + chroma_noise * 0.15

                # Весовая маска по яркости: пик в средних тонах, спад в глубоких тенях и светах
                luma_norm = gray_face_now.astype(np.float32) / 255.0
                luma_weight = np.clip(1.0 - ((luma_norm - 0.5) * 2.0) ** 2, 0.25, 1.0)[..., None]

                face_f = face_f + grain * luma_weight

    out = warped_face.copy()
    out[y0:y1, x0:x1] = np.clip(face_f, 0, 255).astype(np.uint8)
    return out


def make_crop_mask(up_h: int, up_w: int, erode_ratio: float, blur_ratio: float) -> np.ndarray:
    mask = np.ones((up_h, up_w), dtype=np.float32)

    border = max(int(min(up_h, up_w) * erode_ratio), 1)
    mask[:border, :] = 0.0
    mask[-border:, :] = 0.0
    mask[:, :border] = 0.0
    mask[:, -border:] = 0.0

    k = int(min(up_h, up_w) * blur_ratio)
    k = k if k % 2 == 1 else k + 1
    if k >= 3:
        mask = cv2.GaussianBlur(mask, (k, k), 0)

    return mask


class ReActorFaceSwapExtract:
    DESCRIPTION = (
        "Performs face swap without pasting back and outputs aligned raw face crops "
        "along with transformation metadata for external upscaling or restoration."
    )

    @classmethod
    def INPUT_TYPES(cls):
        models = get_models()
        model_list = [os.path.basename(m) for m in models] if models else ["inswapper_128.onnx"]
        return {
            "required": {
                "input_image": (
                    "IMAGE",
                    {"tooltip": "Target image or batch of frames where faces will be swapped."},
                ),
                "swap_model": (
                    model_list,
                    {"tooltip": "Face swap model used to generate the raw aligned face crops."},
                ),
                "source": (
                    ["auto", "source_image", "face_model"], 
                    {
                        "default": "auto",
                        "tooltip": "Which identity source to use. 'auto' prefers source_image and falls back to face_model.",
                    }
                ),
                "input_faces_index": (
                    "STRING", 
                    {
                        "default": "0",
                        "tooltip": "Comma-separated face indices in input_image, e.g. '0' or '0,1'.",
                    }
                ),
                "source_faces_index": (
                    "STRING", 
                    {
                        "default": "0",
                        "tooltip": "Comma-separated face indices in source_image or face_model corresponding to input_faces_index.",
                    },
                ),
            },
            "optional": {
                "source_image": (
                    "IMAGE",
                    {"tooltip": "Reference image containing the source face(s)."},
                ),
                "face_model": (
                    "FACE_MODEL",
                    {"tooltip": "Pre-built ReActor face model (.safetensors) to use instead of source_image."},
                ),
            },
        }

    RETURN_TYPES = ("IMAGE", "REACTOR_FACE_DATA")
    RETURN_NAMES = ("swapped_crops", "face_data")
    FUNCTION = "execute"
    CATEGORY = "🌌 ReActor/Face Swap"

    def _resolve_model_path(self, swap_model: str) -> str:
        for path in get_models():
            if os.path.basename(path) == swap_model:
                return path
        return os.path.join(folder_paths.models_dir, "insightface", swap_model)

    def _call_source_face_model(self, face_model):
        if face_model is not None and face_model != "none":
            return face_model if isinstance(face_model, list) else [face_model]
        else:
            return None
    
    def _call_source_source_image(self, source_image):
        if source_image is None:
            return None
        src_rgb = (source_image[0].cpu().numpy() * 255.0).clip(0, 255).astype(np.uint8)
        src_bgr = cv2.cvtColor(src_rgb, cv2.COLOR_RGB2BGR)
        return detect_faces_with_fallback(src_bgr)
    
    def _get_source_faces(self, source_image, face_model, source: str = "auto"):
        if source_image is None and face_model is None:
            logger.error("Please provide `source_image` or `face_model`")
            return None
        if source == "auto":
            return self._call_source_source_image(source_image) or self._call_source_face_model(face_model)
        elif source == "face_model":
            if face_model is None:
                logger.error("Please provide `face_model`")
                return None
            return self._call_source_face_model(face_model)
        else:
            if source_image is None:
                logger.error("Please provide `source_image`")
                return None
            return self._call_source_source_image(source_image)

    def execute(
        self,
        input_image: torch.Tensor,
        swap_model: str,
        source: str,
        input_faces_index: str,
        source_faces_index: str,
        source_image: torch.Tensor = None,
        face_model=None,
    ):
        source_faces = self._get_source_faces(source_image, face_model, source)
        
        src_indices = parse_indices(source_faces_index)
        tgt_indices = parse_indices(input_faces_index)

        model_path = self._resolve_model_path(swap_model)
        face_swapper = getFaceSwapModel(model_path)

        crops = []
        entries = []
        base_frames = []

        for frame_idx in range(input_image.shape[0]):
            frame_rgb = (input_image[frame_idx].cpu().numpy() * 255.0).clip(0, 255).astype(np.uint8)
            base_frames.append(frame_rgb)

            if not source_faces:
                continue

            frame_bgr = cv2.cvtColor(frame_rgb, cv2.COLOR_RGB2BGR)
            target_faces = detect_faces_with_fallback(frame_bgr)
            if not target_faces:
                continue

            for pair_i, t_idx in enumerate(tgt_indices):
                if t_idx >= len(target_faces) or t_idx < -len(target_faces):
                    continue
                s_idx = src_indices[min(pair_i, len(src_indices) - 1)]
                if s_idx >= len(source_faces) or s_idx < -len(source_faces):
                    continue

                # paste_back=False возвращает сырой выровненный кроп (128x128 или 256x256) и матрицу M
                bgr_fake, M = face_swapper.get(
                    frame_bgr,
                    target_faces[t_idx],
                    source_faces[s_idx],
                    paste_back=False,
                )

                rgb_fake = cv2.cvtColor(bgr_fake, cv2.COLOR_BGR2RGB)
                h, w = rgb_fake.shape[:2]
                crops.append(rgb_fake.astype(np.float32) / 255.0)
                entries.append({
                    "frame_idx": frame_idx,
                    "M": M.astype(np.float64),
                    "orig_size": (w, h),
                    "raw_crop_rgb": rgb_fake,
                })

        if not crops:
            dummy = torch.zeros((1, 128, 128, 3), dtype=torch.float32)
            face_data = {"is_empty": True, "base_frames": base_frames, "entries": []}
            return (dummy, face_data)

        crops_tensor = torch.from_numpy(np.stack(crops, axis=0))
        face_data = {
            "is_empty": False,
            "base_frames": base_frames,
            "entries": entries,
        }
        return (crops_tensor, face_data)


class ReActorFacePasteBack:
    DESCRIPTION = (
        "Recomputes the inverse affine transform for externally upscaled face crops, "
        "matches color, sharpness, and grain, and blends them back into the original frames."
    )

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "upscaled_crops": (
                    "IMAGE",
                    {"tooltip": "Upscaled or restored face crops returned by an external model (e.g. KISR2)."},
                ),
                "face_data": (
                    "REACTOR_FACE_DATA",
                    {"tooltip": "Metadata bundle from ReActor Face Swap Extract."},
                ),
                "mask_erode": (
                    "FLOAT",
                    {
                        "default": 0.06,
                        "min": 0.0,
                        "max": 0.25,
                        "step": 0.01,
                        "tooltip": "Inward border shrink ratio of the auto-generated crop mask to avoid edge seams.",
                    },
                ),
                "mask_blur": (
                    "FLOAT",
                    {
                        "default": 0.12,
                        "min": 0.0,
                        "max": 0.40,
                        "step": 0.01,
                        "tooltip": "Gaussian feathering ratio applied to the auto-generated crop mask edges.",
                    },
                ),
                "color_fix": (
                    ["match_swap", "none"],
                    {
                        "default": "match_swap",
                        "tooltip": "Lab color/contrast transfer from the raw swapped crop to undo upscaler color shifts.",
                    },
                ),
                "sharpness_match": (
                    "FLOAT",
                    {
                        "default": 1,
                        "min": 0.0,
                        "max": 1.0,
                        "step": 0.05,
                        "tooltip": "Strength of reducing excess upscaler sharpness to match the original frame (0 = off).",
                    },
                ),
                "grain_match": (
                    "FLOAT",
                    {
                        "default": 1,
                        "min": 0.0,
                        "max": 1.0,
                        "step": 0.05,
                        "tooltip": "Strength of adding luminance-weighted noise when the original frame is grainier than the upscaled face (0 = off).",
                    },
                ),
                "sigma_hp": (
                    "FLOAT",
                    {
                        "default": 2.5,
                        "min": 0.1,
                        "max": 5.0,
                        "step": 0.1,
                        "tooltip": "High-pass Gaussian sigma controlling detail scale affected by sharpness_match (higher = softer blend).",
                    },
                ),
            },
            "optional": {
                "custom_crop_mask": (
                    "MASK",
                    {"tooltip": "Optional mask in upscaled crop space (e.g. from FaceParsing or MaskingHelper) replacing the default rectangular feathered mask."},
                ),
            },
        }

    RETURN_TYPES = ("IMAGE",)
    RETURN_NAMES = ("image",)
    FUNCTION = "execute"
    CATEGORY = "🌌 ReActor/Face Swap"

    def execute(
        self,
        upscaled_crops: torch.Tensor,
        face_data: dict,
        mask_erode: float,
        mask_blur: float,
        color_fix: str,
        sharpness_match: float,
        grain_match: float,
        sigma_hp: float,
        custom_crop_mask: torch.Tensor = None,
    ):
        frames = [f.copy() for f in face_data["base_frames"]]

        if face_data.get("is_empty", False):
            out = np.stack([f.astype(np.float32) / 255.0 for f in frames], axis=0)
            return (torch.from_numpy(out),)

        entries = face_data["entries"]
        if upscaled_crops.shape[0] != len(entries):
            raise ValueError(
                f"Crop count ({upscaled_crops.shape[0]}) does not match "
                f"face_data entries ({len(entries)})."
            )

        for idx, entry in enumerate(entries):
            frame_idx = entry["frame_idx"]
            target_rgb = frames[frame_idx]
            target_h, target_w = target_rgb.shape[:2]

            up_rgb = (upscaled_crops[idx].cpu().numpy() * 255.0).clip(0, 255).astype(np.uint8)
            up_h, up_w = up_rgb.shape[:2]

            if color_fix == "match_swap":
                up_rgb = match_color_lab(up_rgb, entry["raw_crop_rgb"])

            # IM_up = compute_upscaled_inverse_matrix(
            #     M=entry["M"],
            #     orig_size=entry["orig_size"],
            #     up_size=(up_w, up_h),
            # )

            # warped_face = cv2.warpAffine(
            #     up_rgb,
            #     IM_up,
            #     (target_w, target_h),
            #     flags=cv2.INTER_CUBIC,
            #     borderMode=cv2.BORDER_REPLICATE,
            # )

            IM_up = compute_upscaled_inverse_matrix(
                M=entry["M"],
                orig_size=entry["orig_size"],
                up_size=(up_w, up_h),
            )

            warp_scale = float(np.hypot(IM_up[0, 0], IM_up[1, 0]))
            if warp_scale < 0.85:
                # Pillow LANCZOS корректно масштабирует ядро: убирает алиасинг, но сохраняет чёткость
                pre_w = max(16, int(round(up_w * warp_scale * 1.5)))
                pre_h = max(16, int(round(up_h * warp_scale * 1.5)))
                up_rgb = np.array(
                    Image.fromarray(up_rgb).resize((pre_w, pre_h), Image.Resampling.LANCZOS)
                )
                up_h, up_w = pre_h, pre_w
                IM_up = compute_upscaled_inverse_matrix(
                    M=entry["M"],
                    orig_size=entry["orig_size"],
                    up_size=(up_w, up_h),
                )

            warped_face = cv2.warpAffine(
                up_rgb,
                IM_up,
                (target_w, target_h),
                flags=cv2.INTER_LANCZOS4,
                borderMode=cv2.BORDER_REPLICATE,
            )

            if custom_crop_mask is not None:
                m_idx = min(idx, custom_crop_mask.shape[0] - 1) if custom_crop_mask.ndim == 3 else 0
                raw_m = (
                    custom_crop_mask[m_idx].cpu().numpy()
                    if custom_crop_mask.ndim == 3
                    else custom_crop_mask.cpu().numpy()
                ).astype(np.float32)
                if raw_m.shape[:2] != (up_h, up_w):
                    raw_m = cv2.resize(raw_m, (up_w, up_h), interpolation=cv2.INTER_LINEAR)
                crop_mask = np.clip(raw_m, 0.0, 1.0)
            else:
                crop_mask = make_crop_mask(up_h, up_w, mask_erode, mask_blur)

            warped_mask = cv2.warpAffine(
                crop_mask,
                IM_up,
                (target_w, target_h),
                flags=cv2.INTER_LINEAR,
                borderMode=cv2.BORDER_CONSTANT,
                borderValue=0.0,
            )[..., None]

            warped_face = match_sharpness_and_grain(
                warped_face=warped_face,
                target_rgb=target_rgb,
                warped_mask=warped_mask,
                sharpness_match=sharpness_match,
                grain_match=grain_match,
                seed=frame_idx * 1000 + idx,
                sigma_hp=sigma_hp,
            )

            blended = (
                warped_face.astype(np.float32) * warped_mask
                + target_rgb.astype(np.float32) * (1.0 - warped_mask)
            )
            frames[frame_idx] = np.clip(blended, 0, 255).astype(np.uint8)

        out = np.stack([f.astype(np.float32) / 255.0 for f in frames], axis=0)
        return (torch.from_numpy(out),)
