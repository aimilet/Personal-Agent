"""让独立资源视图共享整棵代理树的输出额度；继承的不可变输出按引用去重计量。"""


class ResourcePool:
    """视图不互相公开，额度统计只读取宿主保存的输出和预留记录。"""

    def __init__(self, limit):
        """总额度沿用主会话 resources 配置，创建子代理不能扩容。"""
        self.limit = limit
        self.members = []

    def add(self, resources):
        """在运行或恢复前登记资源，已完成代理仍计入保留输出的总量。"""
        if resources not in self.members:
            self.members.append(resources)
        resources.pool = self

    def remaining(self):
        """多个代理同步预留时不会跨 await 竞争同一额度。"""
        sizes, reservations = {}, 0
        for resources in self.members:
            reservations += sum(resources._leases.values())
            for key, item in resources.outputs.items():
                sizes[key] = len(item.stdout) + len(item.stderr) + 512
            for key, item in resources.extensions.get("documents", {}).items():
                sizes[key] = len(item["text"].encode("utf-8")) + 512
        return max(0, self.limit - sum(sizes.values()) - reservations)
