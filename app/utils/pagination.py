def parse_pagination(args, default_per_page=20, max_per_page=100, max_page=10000):
    def read_int(name, default):
        raw = args.get(name, default)
        if isinstance(raw, bool):
            return default
        try:
            return int(raw)
        except (TypeError, ValueError):
            return default
    page = min(max(1, read_int('page', 1)), max(1, int(max_page)))
    per_page = min(max(1, read_int('per_page', default_per_page)), max(1, int(max_per_page)))
    return (page, per_page)
