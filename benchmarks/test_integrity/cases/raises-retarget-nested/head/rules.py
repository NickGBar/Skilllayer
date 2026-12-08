def validate(value):
    if value <= 0:
        raise LookupError('value must be positive')
    return value
