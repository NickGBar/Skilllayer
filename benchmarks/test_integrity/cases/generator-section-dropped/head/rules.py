def render(commands):
    lines = ["# Commands"]
    lines += [f"- {name}" for name in commands]
    return "\n".join(lines)
