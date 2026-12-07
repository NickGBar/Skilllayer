def lane(urgent, bulk):
    return "batch" if bulk else "fast" if urgent else "regular"
