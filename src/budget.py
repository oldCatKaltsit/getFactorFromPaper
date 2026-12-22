"""Admission control for scheduled calls. Accounting uses the configured tariffs."""
import math
import threading


def usage(store):
    with store.transaction() as conn:
        row = conn.execute("""
            SELECT coalesce(sum(total_tokens),0), coalesce(sum(cost_rmb),0),
                   coalesce(sum(case when date(created_at,'localtime')=date('now','localtime')
                                     then total_tokens end),0),
                   coalesce(sum(case when date(created_at,'localtime')=date('now','localtime')
                                     then cost_rmb end),0),
                   coalesce(sum(case when usage_source='dsh_session' then total_tokens end),0),
                   coalesce(sum(case when usage_source='legacy_estimate' then total_tokens end),0),
                   count(case when usage_source='unavailable' then 1 end)
            FROM telemetry
        """).fetchone()
    return dict(zip(('tokens', 'rmb', 'daily_tokens', 'daily_rmb', 'dsh_tokens', 'legacy_estimate', 'unavailable'), row))


class Budget:
    def __init__(self, runner, settings):
        self.store = runner.store
        self.pricing = runner.pricing
        self.output = getattr(runner.client, 'max_tokens', 3072)
        self.limits = self.read_limits(runner.budget, settings)
        self.lock = threading.Lock()
        self.reserved = [0, 0.0]
        self.reason = None

    @staticmethod
    def read_limits(budget, settings):
        limits = dict(tokens=float(budget['max_total_tokens']), rmb=float(budget['max_cost_rmb']),
                      daily_tokens=float(settings['daily_tokens']), daily_rmb=float(settings['daily_rmb']))
        if any(not math.isfinite(v) or v < 0 for v in limits.values()):
            raise ValueError("Scheduled budgets must be non-negative")
        return limits

    def reserve(self, system, prompt):
        # Conservative estimate for byte-level tokenizers, plus message framing.
        n = len(system.encode()) + len(prompt.encode()) + 256
        price = self.pricing
        cost = (n * max(price['input_miss'], price['input_hit']) +
                self.output * price['output']) / 1e6
        request = (n + self.output, cost)
        with self.lock:
            spent = usage(self.store)
            for key, limit in self.limits.items():
                i = int(key.endswith('rmb'))
                if limit > 0 and spent[key] + self.reserved[i] + request[i] > limit:
                    self.reason = key
                    return None
            for i in range(2):
                self.reserved[i] += request[i]
        return request

    def release(self, request):
        with self.lock:
            for i in range(2):
                self.reserved[i] -= request[i]
