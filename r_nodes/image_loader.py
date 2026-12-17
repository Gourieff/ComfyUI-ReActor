import os
from pathlib import Path
from PIL import Image, ImageOps
import numpy as np
import torch
from scripts.reactor_logger import logger


class ReActorImageLoaderFromPath: 
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("STRING", {
                    "default": "",
                    "multiline": False,
                    "dynamicPrompts": False
                }),
            },
        }
    
    RETURN_TYPES = ("IMAGE", "MASK", "STRING", "STRING", "STRING")
    RETURN_NAMES = ("IMAGE", "MASK", "path", "filename", "filename_full")
    FUNCTION = "load_image"
    CATEGORY = "🌌 ReActor/Utils"
    OUTPUT_NODE = True
    
    def load_image(self, image):
        if not image or not os.path.exists(image):
            # Создаем пустое изображение если ничего не загружено
            empty_image = torch.zeros((1, 64, 64, 3), dtype=torch.float32)
            empty_mask = torch.ones((1, 64, 64), dtype=torch.float32)
            return (empty_image, empty_mask, "", "", "")
        
        try:
            img = Image.open(image)
            img = ImageOps.exif_transpose(img)

            original_name = Path(image).name
            filename_full = original_name
            filename = Path(image).stem
            
            # Конвертируем в RGB
            if img.mode == 'RGBA':
                # Разделяем изображение и альфа-канал
                rgb_img = img.convert('RGB')
                mask = np.array(img.getchannel('A')).astype(np.float32) / 255.0
                mask = torch.from_numpy(mask).unsqueeze(0)
            else:
                rgb_img = img.convert('RGB')
                mask = torch.ones((1, img.size[1], img.size[0]), dtype=torch.float32)
            
            # Конвертируем в тензор
            rgb_img_np = np.array(rgb_img).astype(np.float32) / 255.0
            rgb_img_tensor = torch.from_numpy(rgb_img_np).unsqueeze(0)

            path = image
            
            return (rgb_img_tensor, mask, path, filename, filename_full,)
            
        except Exception as e:
            logger.error(f"Error loading image: {e}")
            empty_image = torch.zeros((1, 64, 64, 3), dtype=torch.float32)
            empty_mask = torch.ones((1, 64, 64), dtype=torch.float32)
            return (empty_image, empty_mask, "", "", "")

    @classmethod
    def IS_CHANGED(cls, image, **kwargs):
        if image and os.path.exists(image):
            mtime = os.path.getmtime(image)
            return float(mtime)
        return float("nan")
    
    @classmethod
    def VALIDATE_INPUTS(cls, image, **kwargs):
        if image and not os.path.exists(image):
            return "File not found"
        return True
