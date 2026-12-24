"""The director selects public topics by ID. No visual context enters search requests."""
from __future__ import annotations

import json
from time import time_ns

from src.runtime_cancellation import CancellationRequested, raise_if_cancel_requested
from .learning.guide_catalog import GuideCatalog
from .reference_search import SearchError
from .vision_response import transport_label


class DirectorResearch:
    def __init__(self, options, search, indexer, folder):
        self.seeds = tuple(options.public_questions)
        self.search = search
        self.indexer = indexer
        self.guide = GuideCatalog(options.public_guide, self.seeds) if options.public_guide else None
        self.answers = {}
        self.log = folder/'research.jsonl'
        self.records = []
        self.index_events = []
        self.activity = None

    def choices(self, cancel):
        if self.guide:
            self.guide.refresh(self.indexer, self.answers, cancel)
            return self.guide.choices(self.answers)
        return {i:q for i,q in enumerate(self.seeds) if q not in self.answers}

    def notes(self):
        return [dict(question=q, note=a['note'], sources=a['sources'])
                for q,a in list(self.answers.items())[-3:]]

    def lookup(self, index, query, cancel):
        raise_if_cancel_requested(cancel)
        if type(index) is not int or self.choices(cancel).get(index) != query:
            raise ValueError('Public topic not authorized or already answered.')
        source = self.guide.reserve(query, self.answers) if self.guide else None
        record = dict(time_ns=time_ns(), index=index, query=query, indexed_from=source)
        if self.activity:
            self.activity.mark('research', 'working', 'search', query)
        try:
            answer = self.search(query=query, cancel=cancel)
            raise_if_cancel_requested(cancel)
            if not answer['sources'] or not answer['note'].strip():
                raise SearchError('Search returned no cited evidence.')
            record.update(status='completed', **answer)
            self.answers[query] = answer
        except CancellationRequested:
            record.update(status='cancelled')
            raise
        except Exception as exc:
            record.update(status='failed', error=str(exc) if isinstance(exc, SearchError) else transport_label(exc))
            raise
        finally:
            if self.activity:
                if record['status'] == 'completed':
                    self.activity.mark('research', 'ready', 'sources', record['note'])
                elif record['status'] == 'cancelled':
                    self.activity.mark('research', 'waiting', 'cancelled')
                else:
                    self.activity.mark('research', 'failed', 'error', record['error'])
            self.records.append(record)
            with self.log.open('a', encoding='utf8') as out:
                print(json.dumps(record, ensure_ascii=False), file=out)
        return json.dumps(dict(note=answer['note'], sources=answer['sources']), ensure_ascii=False)

    def finish(self):
        if self.guide:
            self.index_events.extend(self.guide.finish_attempt())

    def summary(self):
        return dict(lookups=self.records, public_index=self.index_events, log=str(self.log))
