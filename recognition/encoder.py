import os

from config import FACE_MODEL, FACE_DET_SIZE


class FaceEncoder:
    """InsightFace encoder.

    Model downloads on first use to ~/.insightface (or $INSIGHTFACE_HOME).
    On Render set INSIGHTFACE_HOME=/tmp/insightface. Model/det size come
    from config.py: buffalo_l (640) locally, buffalo_s (320) on Render free
    so the 512 MB instance does not OOM at import time. The encoder itself
    is only created when the first recognition request arrives (see app.py
    lazy loader), never at web-server startup.
    """

    def __init__(self):
        from insightface.app import FaceAnalysis

        self.app = FaceAnalysis(
            name=FACE_MODEL,
            root=os.environ.get("INSIGHTFACE_HOME") or None,
            providers=["CPUExecutionProvider"],
        )
        size = int(FACE_DET_SIZE)
        self.app.prepare(ctx_id=-1, det_size=(size, size))

    def get_face(self, frame):
        faces = self.app.get(frame)
        if len(faces) == 0:
            return None
        return faces[0]

    def get_embedding(self, frame):
        face = self.get_face(frame)
        if face is None:
            return None
        return face.embedding
