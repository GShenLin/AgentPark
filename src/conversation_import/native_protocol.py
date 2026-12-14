"""Bounded request/response protocol shared by native App source adapters."""
import json


class NativeReadSession:
    def __init__(self, socket, label: str):
        self.socket, self.label, self.next_id = socket, label, 0

    def _evaluate(self, expression: str) -> dict:
        self.next_id += 1
        identity = self.next_id
        self.socket.send(json.dumps({'id': identity, 'method': 'Runtime.evaluate', 'params': {
            'expression': expression, 'awaitPromise': True, 'returnByValue': True, 'timeout': 60000}}))
        while True:
            message = json.loads(self.socket.recv(timeout=65))
            if not isinstance(message, dict):
                raise ValueError(f'{self.label} returned an invalid protocol message')
            if message.get('id') != identity:
                if 'method' in message:
                    continue
                raise RuntimeError(f'Unexpected {self.label} native response identifier')
            if 'error' in message:
                raise RuntimeError(f'{self.label} 拒绝读取会话：' + str(message['error'].get('message', 'protocol error')))
            result = message.get('result')
            if not isinstance(result, dict):
                raise ValueError(f'Invalid {self.label} native response')
            if 'exceptionDetails' in result:
                detail = result['exceptionDetails']
                description = detail.get('exception', {}).get('description', detail.get('text', ''))
                raise RuntimeError(f'{self.label} 会话读取失败：' + str(description)[:500])
            remote = result.get('result')
            if not isinstance(remote, dict) or not isinstance(remote.get('value'), dict):
                raise ValueError(f'{self.label} did not return an original conversation object')
            return remote['value']
