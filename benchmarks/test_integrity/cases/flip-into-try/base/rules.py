class Key:
    def __init__(self, kind):
        self.kind = kind

    def sign(self, data):
        if self.kind != "rsa":
            raise NotImplementedError("unsupported key")
        return b"rsa:" + data


def load(kind):
    return Key(kind)
