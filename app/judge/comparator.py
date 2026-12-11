class Comparator:
    @staticmethod
    def _iter_normalized_lines(text: str):
        n = len(text)
        pos = 0
        while pos <= n:
            nl = text.find('\n', pos)
            if nl == -1:
                segment = text[pos:]
                if '\r' in segment:
                    for sub in segment.split('\r'):
                        yield sub.rstrip(' \t')
                else:
                    yield segment.rstrip(' \t')
                break
            segment = text[pos:nl]
            if segment.endswith('\r'):
                segment = segment[:-1]
            if '\r' in segment:
                for sub in segment.split('\r'):
                    yield sub.rstrip(' \t')
            else:
                yield segment.rstrip(' \t')
            pos = nl + 1

    @staticmethod
    def _normalize(text: str) -> list[str]:
        lines = list(Comparator._iter_normalized_lines(text))
        while lines and lines[-1] == '':
            lines.pop()
        return lines

    def compare(self, user_output: str, expected_output: str) -> bool:
        if user_output is None:
            user_output = ''
        if expected_output is None:
            expected_output = ''
        if user_output.startswith('\ufeff'):
            user_output = user_output.lstrip('\ufeff')
        if expected_output.startswith('\ufeff'):
            expected_output = expected_output.lstrip('\ufeff')
        if user_output == expected_output:
            return True
        if len(user_output) <= 65536 and len(expected_output) <= 65536 and user_output.rstrip(' \t\r\n') == expected_output.rstrip(' \t\r\n'):
            return True
        it_u = self._iter_normalized_lines(user_output)
        it_e = self._iter_normalized_lines(expected_output)
        while True:
            u = next(it_u, None)
            e = next(it_e, None)
            if u is None and e is None:
                return True
            if u is None:
                return e == '' and all(line == '' for line in it_e)
            if e is None:
                return u == '' and all(line == '' for line in it_u)
            if u != e:
                return False
