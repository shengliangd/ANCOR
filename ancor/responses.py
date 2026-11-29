"""One response-event projection shared by native and hosted entry adapters."""
import json


def record_response_event(store, row):
    try:
        reference = json.loads(row.get('answer_reference') or '{}')
    except (TypeError, ValueError):
        reference = {}
    meta = reference if isinstance(reference, dict) else {}
    with store._transaction() as db:
        business_reply = db.execute(
            'SELECT 1 FROM question_replies r JOIN changes c ON c.id=r.change_id '
            'WHERE r.question_id=? AND r.body=? AND c.committed_at IS NOT NULL '
            'AND c.confirmation_reference=? LIMIT 1',
            (row['id'], row['answer'], row.get('answer_reference')),
        ).fetchone()
    confirmed = bool(business_reply) or meta.get('source') == 'native_clarify_response'
    return store.add_event('notification.response', {
        'notification_id': row['id'], 'body': row['answer'],
        'request_id': row.get('request_id'), 'reference': row.get('answer_reference'),
        'source': 'confirmed_question_reply' if business_reply else meta.get('source') or 'interactor_transcription',
        'confirmed': confirmed, 'authorization': False,
    }, source_key='notification.response:' + row['id'])
