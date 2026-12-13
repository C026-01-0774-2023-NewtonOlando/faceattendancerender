from recognition.encoder import FaceEncoder
from recognition.matcher import FaceMatcher
from recognition.embedding_manager import (
    EmbeddingManager
)
from config import EMBEDDINGS_DIR


class FaceRecognizer:

    def __init__(self):

        self.encoder = FaceEncoder()

        self.matcher = FaceMatcher()

        self.manager = EmbeddingManager(EMBEDDINGS_DIR)

        self.manager.load()

    def recognize(self, frame):

        print(
            "\n===== RECOGNITION ====="
        )

        embedding = self.encoder.get_embedding(
            frame
        )

        if embedding is None:

            print(
                "NO FACE DETECTED"
            )

            return None, 0

        database = self.manager.get()

        if len(database) == 0:

            print(
                "NO EMBEDDINGS FOUND"
            )

            return None, 0

        student_id, score = self.matcher.match(

            embedding,

            database

        )

        print(
            "\nBEST MATCH:",
            student_id,
            round(score, 4)
        )

        if score >= 0.55:

            return student_id, score

        return None, score