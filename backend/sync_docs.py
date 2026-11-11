import chromadb
from app.config import settings
from app.dependencies import get_supabase_client
from app.services.document_processor import document_processor
from app.services.chroma_service import chroma_service

def main():
    supabase = get_supabase_client()
    client = chromadb.PersistentClient(path=settings.CHROMA_DATA_PATH)
    col = client.get_collection('ekms_documents')

    existing_doc_ids = set()
    for m in col.get()['metadatas']:
        if 'document_id' in m:
            existing_doc_ids.add(m['document_id'])

    sb_docs = supabase.table('documents').select('*').execute().data
    # Prioritize Attendance policy V.22
    sb_docs.sort(key=lambda d: 0 if "attendance policy v.22" in d.get("title", "").lower() else 1)

    for doc in sb_docs:
        doc_id = doc['id']
        title = doc.get('title', 'Unknown')
        if doc_id in existing_doc_ids:
            print(f"Already in Chroma: {title}")
            continue

        print(f"Syncing missing doc: {title} ({doc_id})...")
        try:
            file_bytes = supabase.storage.from_('documents').download(doc['storage_path'])
            chunks = document_processor.process_document(
                file_bytes=file_bytes,
                filename=doc['filename'],
                document_id=doc_id,
                metadata={
                    'id': doc_id,
                    'title': title,
                    'filename': doc['filename'],
                    'department': doc['department'],
                    'allowed_departments': doc.get('allowed_departments', ['All']),
                    'allowed_roles': ['All'],
                    'is_public': True
                },
                content_type=doc.get('content_type', 'auto')
            )
            if chunks:
                chroma_service.add_documents(chunks)
                existing_doc_ids.add(doc_id)
                print(f"Added {len(chunks)} chunks to Chroma for {title}!")
        except Exception as e:
            print(f"Failed to sync {title}: {e}")

    print("Sync complete. New total chunks in Chroma:", col.count())

if __name__ == '__main__':
    main()
