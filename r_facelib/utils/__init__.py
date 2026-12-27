import torch
from .face_utils import align_crop_face_landmarks, compute_increased_bbox, get_valid_bboxes, paste_face_back
from .misc import img2tensor, load_file_from_url, download_pretrained_models, scandir

__all__ = [
    'align_crop_face_landmarks', 'compute_increased_bbox', 'get_valid_bboxes', 'load_file_from_url', 
    'download_pretrained_models', 'paste_face_back', 'img2tensor', 'scandir'
]

def load_local_checkpoint(path, map_location="cpu"):
    """Load local ReActor model archives (including pre-zip .pth files)."""
    import inspect
    kwargs = {} if map_location is None else {"map_location": map_location}
    if "weights_only" in inspect.signature(torch.load).parameters:
        kwargs["weights_only"] = False
    return torch.load(path, **kwargs)
