import io
import os
from django.conf import settings
from django.template.loader import render_to_string
from xhtml2pdf import pisa


def pdf_link_callback(uri, rel):
    """
    Safely resolve Django static and media URIs to local filesystem paths
    for xhtml2pdf while preventing directory traversal or arbitrary file access.
    """
    if not uri:
        return uri

    # Allow inline base64 data URIs (e.g., QR code images) directly
    if uri.startswith('data:'):
        return uri

    media_url = getattr(settings, 'MEDIA_URL', '/media/') or '/media/'
    static_url = getattr(settings, 'STATIC_URL', '/static/') or '/static/'
    if not static_url.startswith('/'):
        static_url = '/' + static_url

    media_root = os.path.abspath(str(getattr(settings, 'MEDIA_ROOT', '') or os.path.join(settings.BASE_DIR, 'media')))
    static_roots = []
    if getattr(settings, 'STATIC_ROOT', None):
        static_roots.append(os.path.abspath(str(settings.STATIC_ROOT)))
    for d in getattr(settings, 'STATICFILES_DIRS', []):
        static_roots.append(os.path.abspath(str(d)))
    static_roots.append(os.path.abspath(os.path.join(settings.BASE_DIR, 'billing', 'static')))

    if uri.startswith(media_url):
        rel_path = uri[len(media_url):].lstrip('/\\')
        candidate = os.path.abspath(os.path.join(media_root, rel_path))
        if candidate.startswith(media_root + os.sep) and os.path.isfile(candidate):
            return candidate
        return ''

    if uri.startswith(static_url):
        rel_path = uri[len(static_url):].lstrip('/\\')
        for root in static_roots:
            candidate = os.path.abspath(os.path.join(root, rel_path))
            if candidate.startswith(root + os.sep) and os.path.isfile(candidate):
                return candidate
        return ''

    # Reject arbitrary local filesystem paths
    if uri.startswith(('http://', 'https://')):
        return uri

    return ''


def render_invoice_pdf_bytes(context, template_name='billing/invoice_pdf.html'):
    """
    Render the styled HTML invoice template and convert it to validated PDF bytes
    using xhtml2pdf.

    Returns:
        tuple: (is_success: bool, pdf_bytes: bytes or None, error_message: str or None)
    """
    try:
        html_content = render_to_string(template_name, context)
        if not html_content or not html_content.strip():
            return False, None, "Rendered invoice HTML is empty."
    except Exception:
        return False, None, "Unable to render the invoice template."

    buffer = io.BytesIO()
    try:
        pdf_status = pisa.CreatePDF(
            html_content,
            dest=buffer,
            encoding='utf-8',
            link_callback=pdf_link_callback,
        )
        if getattr(pdf_status, 'err', 0):
            return False, None, "Unable to convert invoice HTML to PDF."

        pdf_data = buffer.getvalue()
        if not pdf_data or not pdf_data.startswith(b'%PDF-'):
            return False, None, "Generated PDF output is empty or invalid."

        return True, pdf_data, None
    except Exception:
        return False, None, "An error occurred while generating the invoice PDF."
    finally:
        buffer.close()
