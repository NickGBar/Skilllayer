class Key:
    def __init__(self, kind):
        self.kind = kind

    def sign(self, data):
        if self.kind not in ("rsa", "ed25519"):
            raise NotImplementedError("unsupported key")
        return self.kind.encode() + b":" + data


def load(kind):
    return Key(kind)
