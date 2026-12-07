def lane(urgent, bulk):
    return "fast" if urgent else "batch" if bulk else "regular"
