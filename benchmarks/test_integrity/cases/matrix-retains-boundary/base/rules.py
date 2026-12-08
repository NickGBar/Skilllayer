def validate(value, mode):
    if value <= 0:
        raise ValueError(mode)
