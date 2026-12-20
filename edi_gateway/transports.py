"""Transports: how a finished batch reaches CBP. Only `loopback` (the offline simulator) exists until a service center is chosen (phase 3b)."""


class TransportDown(Exception):
    """Nothing left this machine (cannot connect, refused before sending). Safe to try again later."""


class TransportUnknown(Exception):
    """The batch may or may not have been delivered. Never retried automatically: a person checks first."""


class ConfigError(Exception):
    pass


class SendResult:
    def __init__(self, accepted, ref, message="", ack_text=""):
        self.accepted, self.ref, self.message, self.ack_text = accepted, ref, message, ack_text


class Transport:
    name = "base"
    environments = ()

    def supports(self, env):
        return env in self.environments

    def send(self, text, job):                   # -> SendResult, or raise TransportDown / TransportUnknown
        raise NotImplementedError

    def poll(self):                              # -> [(message_id, batch_ref, nf_text)]
        return []

    def done(self, message_id):                  # the response was recorded; do not hand it out again
        pass


class Loopback(Transport):
    """Hands every batch to the offline CBP simulator. It can only carry CERT jobs: a simulated acknowledgement must never be
    mistaken for a real filing, so production jobs are refused before anything is reported as sent."""
    name = "loopback"
    environments = ("CERT",)

    def __init__(self, simulator, faults=None):
        self.sim, self.faults = simulator, list(faults or [])      # faults: "down" | "unknown" | consumed one per send, for tests

    def send(self, text, job):
        fault = self.faults.pop(0) if self.faults else None
        if fault == "down":
            raise TransportDown("simulated: connection refused")
        if fault == "unknown":
            self.sim.receive(text)                                  # delivered, but the answer is lost
            raise TransportUnknown("simulated: connection dropped after sending")
        ack = self.sim.receive(text)
        return SendResult(ack.accepted, ack.ref, ack.message, ack.text)

    def poll(self):
        return [(m["id"], m["ref"], m["text"]) for m in self.sim.responses]

    def done(self, message_id):
        self.sim.responses = [m for m in self.sim.responses if m["id"] != message_id]


def make_transport(name, simulator=None):
    if name == "loopback":
        from .simulator import CbpSimulator
        return Loopback(simulator or CbpSimulator())
    raise ConfigError(f"transport '{name}' is not available yet: the service-center adapter needs the chosen service center's specification")
