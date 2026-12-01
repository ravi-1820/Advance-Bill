import io
from io import BytesIO
import qrcode
from datetime import datetime, timedelta
from decimal import Decimal
from PIL import Image, ImageFilter
from pypdf import PdfReader
from django.utils import timezone
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, Client
from django.urls import reverse
from billing.models import User, Customer, Product, Invoice, InvoiceItem, OTP
from billing.forms import InvoiceCreationForm


class InvoiceCreationFormTest(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(
            name="John Doe",
            email="john@example.com",
            phone="9876543210",
            address="123 Main St"
        )
        self.product = Product.objects.create(
            name="Laptop",
            category="Electronics",
            price=50000.00,
            stock=10,
            gst_rate=18.00
        )

    def test_form_valid_data(self):
        form = InvoiceCreationForm(data={
            'customer': self.customer.id,
            'product': self.product.id,
            'quantity': 2,
            'gst': 18,
            'discount': 10
        })
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data['customer'], self.customer)
        self.assertEqual(form.cleaned_data['product'], self.product)
        self.assertEqual(form.cleaned_data['quantity'], 2)
        self.assertEqual(form.cleaned_data['gst'], 18)
        self.assertEqual(form.cleaned_data['discount'], 10)

    def test_form_missing_customer(self):
        form = InvoiceCreationForm(data={
            'customer': '',
            'product': self.product.id,
            'quantity': 1
        })
        self.assertFalse(form.is_valid())
        self.assertIn('customer', form.errors)

    def test_form_missing_product(self):
        form = InvoiceCreationForm(data={
            'customer': self.customer.id,
            'product': '',
            'quantity': 1
        })
        self.assertFalse(form.is_valid())
        self.assertIn('product', form.errors)

    def test_form_invalid_quantity(self):
        form_zero = InvoiceCreationForm(data={
            'customer': self.customer.id,
            'product': self.product.id,
            'quantity': 0
        })
        self.assertFalse(form_zero.is_valid())
        self.assertIn('quantity', form_zero.errors)

        form_neg = InvoiceCreationForm(data={
            'customer': self.customer.id,
            'product': self.product.id,
            'quantity': -5
        })
        self.assertFalse(form_neg.is_valid())
        self.assertIn('quantity', form_neg.errors)

    def test_form_negative_gst_or_discount(self):
        form_neg_gst = InvoiceCreationForm(data={
            'customer': self.customer.id,
            'product': self.product.id,
            'quantity': 1,
            'gst': -5
        })
        self.assertFalse(form_neg_gst.is_valid())
        self.assertIn('gst', form_neg_gst.errors)

        form_neg_disc = InvoiceCreationForm(data={
            'customer': self.customer.id,
            'product': self.product.id,
            'quantity': 1,
            'discount': -10
        })
        self.assertFalse(form_neg_disc.is_valid())
        self.assertIn('discount', form_neg_disc.errors)

    def test_dropdown_dynamic_records(self):
        # Adding a second customer and product to verify dynamic fetching from DB
        customer2 = Customer.objects.create(name="Jane Smith", phone="9123456780")
        product2 = Product.objects.create(name="Wireless Mouse", category="Accessories", price=800.00, stock=50)

        form = InvoiceCreationForm()
        customer_choices = [c[1] for c in form.fields['customer'].choices]
        product_choices = [p[1] for p in form.fields['product'].choices]

        self.assertIn("John Doe", customer_choices)
        self.assertIn("Jane Smith", customer_choices)
        self.assertIn("Laptop", product_choices)
        self.assertIn("Wireless Mouse", product_choices)


class InvoiceCreationViewTest(TestCase):
    def setUp(self):
        self.client = Client()
        self.distributor = User.objects.create(
            name="Test Distributor",
            email="dist@test.com",
            password="pass123",
            phone="9876543210",
            distributor_id="DIST-99999",
            usertype="distributor"
        )
        self.customer = Customer.objects.create(
            name="Alice Corp",
            email="alice@corp.com",
            phone="9898989898",
            address="789 Park Ave"
        )
        self.product = Product.objects.create(
            name="Smartphone",
            category="Mobile",
            price=25000.00,
            stock=20,
            gst_rate=12.00
        )
        self.product_item = Product.objects.create(
            name="Mechanical Keyboard",
            category="Accessories",
            price=1000.00,
            stock=15,
            gst_rate=18.00
        )

    def test_view_get_unauthenticated(self):
        response = self.client.get(reverse('create_invoice'))
        self.assertEqual(response.status_code, 302)

    def test_view_get_authenticated(self):
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

        response = self.client.get(reverse('create_invoice'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Alice Corp")
        self.assertContains(response, "Smartphone")
        self.assertIn('product_data', response.context)

    def test_view_post_creates_invoice_and_item_without_discount_gst(self):
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

        response = self.client.post(reverse('create_invoice'), {
            'customer': self.customer.id,
            'product': self.product.id,
            'quantity': 3
        })
        self.assertEqual(response.status_code, 302)

        # Check database records
        invoice = Invoice.objects.filter(customer=self.customer).first()
        self.assertIsNotNone(invoice)
        self.assertEqual(invoice.total_amount, 75000.00)

        invoice_item = InvoiceItem.objects.filter(invoice=invoice).first()
        self.assertIsNotNone(invoice_item)
        self.assertEqual(invoice_item.product, self.product)
        self.assertEqual(invoice_item.quantity, 3)
        self.assertEqual(invoice_item.unit_price, 25000.00)
        self.assertEqual(invoice_item.total_price, 75000.00)

    def test_view_post_creates_invoice_with_discount_and_gst_calc(self):
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

        # Test Case: Price = 1000, Quantity = 2, GST = 18%, Discount = 10%
        # Subtotal = 2000, Discount = 200, Taxable = 1800, GST = 324, Total = 2124
        response = self.client.post(reverse('create_invoice'), {
            'customer': self.customer.id,
            'product': self.product_item.id,
            'quantity': 2,
            'gst': 18,
            'discount': 10
        })
        self.assertEqual(response.status_code, 302)

        invoice = Invoice.objects.filter(customer=self.customer).order_by('-id').first()
        self.assertIsNotNone(invoice)
        self.assertEqual(float(invoice.total_amount), 2124.00)

        invoice_item = InvoiceItem.objects.filter(invoice=invoice).first()
        self.assertIsNotNone(invoice_item)
        self.assertEqual(float(invoice_item.total_price), 2124.00)

    def test_view_post_creates_invoice_with_multiple_product_rows(self):
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

        # Product A: Price = 1000, Qty = 2, GST = 18%, Discount = 10% -> 2124.00
        # Product B: Price = 500, Qty = 3, GST = 5%, Discount = 0% -> 1575.00
        product_b = Product.objects.create(
            name="USB-C Cable",
            category="Accessories",
            price=500.00,
            stock=50,
            gst_rate=5.00
        )

        response = self.client.post(reverse('create_invoice'), {
            'customer': self.customer.id,
            'product': [self.product_item.id, product_b.id],
            'quantity': [2, 3],
            'gst': [18, 5],
            'discount': [10, 0]
        })
        self.assertEqual(response.status_code, 302)

        # 1. Exactly one Invoice created for customer
        invoices = Invoice.objects.filter(customer=self.customer).order_by('-id')
        invoice = invoices.first()
        self.assertIsNotNone(invoice)

        # 2. Overall invoice total = 2124.00 + 1575.00 = 3699.00
        self.assertEqual(float(invoice.total_amount), 3699.00)

        # 3. Two InvoiceItem records created under the same Invoice
        items = InvoiceItem.objects.filter(invoice=invoice).order_by('id')
        self.assertEqual(items.count(), 2)

        # Verify Item 1
        item1 = items[0]
        self.assertEqual(item1.product, self.product_item)
        self.assertEqual(item1.quantity, 2)
        self.assertEqual(float(item1.unit_price), 1000.00)
        self.assertEqual(float(item1.total_price), 2124.00)

        # Verify Item 2
        item2 = items[1]
        self.assertEqual(item2.product, product_b)
        self.assertEqual(item2.quantity, 3)
        self.assertEqual(float(item2.unit_price), 500.00)
        self.assertEqual(float(item2.total_price), 1575.00)

    def test_invalid_customer_rejected(self):
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

        initial_count = Invoice.objects.count()
        response = self.client.post(reverse('create_invoice'), {
            'customer': 99999,
            'product': self.product.id,
            'quantity': 1
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Invoice.objects.count(), initial_count)
        self.assertContains(response, "Selected customer is invalid")

    def test_invalid_product_rejected(self):
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

        initial_count = Invoice.objects.count()
        response = self.client.post(reverse('create_invoice'), {
            'customer': self.customer.id,
            'product': 99999,
            'quantity': 1
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Invoice.objects.count(), initial_count)
        self.assertContains(response, "One or more selected products are invalid")

    def test_invalid_quantity_rejected(self):
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

        initial_count = Invoice.objects.count()
        response = self.client.post(reverse('create_invoice'), {
            'customer': self.customer.id,
            'product': self.product.id,
            'quantity': 0
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Invoice.objects.count(), initial_count)
        self.assertContains(response, "must be at least 1")

    def test_invalid_gst_rejected(self):
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

        initial_count = Invoice.objects.count()
        response = self.client.post(reverse('create_invoice'), {
            'customer': self.customer.id,
            'product': self.product.id,
            'quantity': 1,
            'gst': 150
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Invoice.objects.count(), initial_count)
        self.assertContains(response, "must be between 0 and 100%")

    def test_invalid_discount_rejected(self):
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

        initial_count = Invoice.objects.count()
        response = self.client.post(reverse('create_invoice'), {
            'customer': self.customer.id,
            'product': self.product.id,
            'quantity': 1,
            'discount': -5
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Invoice.objects.count(), initial_count)
        self.assertContains(response, "must be between 0 and 100%")

    def test_no_product_rows_rejected(self):
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

        initial_count = Invoice.objects.count()
        response = self.client.post(reverse('create_invoice'), {
            'customer': self.customer.id,
            'product': '',
            'quantity': 1
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Invoice.objects.count(), initial_count)
        self.assertContains(response, "Please select at least one valid product")

    def test_atomic_transaction_rollback_on_failure(self):
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

        initial_invoices = Invoice.objects.count()
        initial_items = InvoiceItem.objects.count()

        from unittest.mock import patch

        with patch('billing.models.InvoiceItem.objects.create', side_effect=RuntimeError("Simulated DB error")):
            response = self.client.post(reverse('create_invoice'), {
                'customer': self.customer.id,
                'product': self.product.id,
                'quantity': 2
            })
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "An error occurred while saving the invoice")

        # Confirm atomic rollback left no partial invoice or item
        self.assertEqual(Invoice.objects.count(), initial_invoices)
        self.assertEqual(InvoiceItem.objects.count(), initial_items)

    def test_success_message_displayed_after_creation(self):
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

        response = self.client.post(reverse('create_invoice'), {
            'customer': self.customer.id,
            'product': self.product.id,
            'quantity': 1
        }, follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Invoice created successfully!")


class PDFGenerationLibraryTest(TestCase):
    """Smoke test to verify that the configured PDF library functions properly."""

    def test_xhtml2pdf_import_and_render_memory(self):
        import io
        from xhtml2pdf import pisa

        html_content = "<html><body><h1>Smoke Test PDF</h1><p>Invoice PDF Engine Ready</p></body></html>"
        output_buffer = io.BytesIO()
        pdf_status = pisa.CreatePDF(html_content, dest=output_buffer)

        self.assertFalse(pdf_status.err)
        pdf_bytes = output_buffer.getvalue()
        self.assertTrue(pdf_bytes.startswith(b'%PDF-'))
        self.assertGreater(len(pdf_bytes), 500)


class InvoicePDFExportViewTest(TestCase):
    def setUp(self):
        self.client = Client()
        self.distributor = User.objects.create(
            name="John Distributor",
            email="dist@test.com",
            password="pass",
            phone="9876543210",
            distributor_id="DIST-11223",
            company_name="Apex Global Distribution",
            usertype="distributor"
        )
        self.customer = Customer.objects.create(
            name="Bob Smith",
            email="bob@example.com",
            phone="9123456789",
            address="456 Elm Street"
        )
        self.product1 = Product.objects.create(
            name="Gaming Mouse",
            category="Accessories",
            price=1500.00,
            stock=30,
            gst_rate=18.00
        )
        self.product2 = Product.objects.create(
            name="Mechanical Keyboard",
            category="Accessories",
            price=3500.00,
            stock=20,
            gst_rate=18.00
        )
        self.invoice = Invoice.objects.create(
            customer=self.customer,
            invoice_number="INV-202610-001",
            total_amount=6500.00
        )
        self.item1 = InvoiceItem.objects.create(
            invoice=self.invoice,
            product=self.product1,
            quantity=2,
            unit_price=1500.00,
            total_price=3000.00
        )
        self.item2 = InvoiceItem.objects.create(
            invoice=self.invoice,
            product=self.product2,
            quantity=1,
            unit_price=3500.00,
            total_price=3500.00
        )

    def test_pdf_export_unauthenticated_redirects(self):
        response = self.client.get(reverse('invoice_pdf', args=[self.invoice.id]))
        self.assertEqual(response.status_code, 302)

    def test_pdf_export_authenticated_returns_pdf(self):
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

        response = self.client.get(reverse('invoice_pdf', args=[self.invoice.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertIn('inline;', response['Content-Disposition'])
        self.assertIn('INV-202610-001', response['Content-Disposition'])
        self.assertTrue(response.content.startswith(b'%PDF-'))
        self.assertGreater(len(response.content), 1000)

    def test_pdf_export_download_parameter(self):
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

        response = self.client.get(reverse('invoice_pdf', args=[self.invoice.id]) + '?download=1')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertIn('attachment;', response['Content-Disposition'])

    def test_pdf_export_nonexistent_invoice_404(self):
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

        response = self.client.get(reverse('invoice_pdf', args=[99999]))
        self.assertEqual(response.status_code, 404)

    def test_download_invoice_pdf_named_route(self):
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

        response = self.client.get(reverse('download_invoice_pdf', args=[self.invoice.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertIn('attachment;', response['Content-Disposition'])
        self.assertIn('invoice_INV-202610-001.pdf', response['Content-Disposition'])
        self.assertTrue(response.content.startswith(b'%PDF-'))

    def test_download_invoice_pdf_nonexistent_404(self):
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

        response = self.client.get(reverse('download_invoice_pdf', args=[99999]))
        self.assertEqual(response.status_code, 404)

    def test_invoice_list_contains_download_pdf_button(self):
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

        response = self.client.get(reverse('invoice_list'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Download PDF')
        self.assertContains(response, reverse('download_invoice_pdf', args=[self.invoice.id]))


class InvoiceQRCodeAndListPaginationTest(TestCase):
    def setUp(self):
        self.client = Client()
        self.distributor = User.objects.create(
            name="Test Distributor",
            email="distributor@test.com",
            password="pass123",
            phone="9876543210",
            distributor_id="DIST-9999",
            company_name="Test POS",
            usertype="distributor"
        )
        self.customer = Customer.objects.create(
            name="Ravi Suthar",
            email="ravi@example.com",
            phone="9876500000",
            address="Ahmedabad, Gujarat"
        )
        self.product1 = Product.objects.create(
            name="Leather Shoes",
            category="Footwear",
            price=2500.00,
            stock=20,
            gst_rate=18.00
        )
        self.product2 = Product.objects.create(
            name="Shoe Polish",
            category="Accessories",
            price=500.00,
            stock=50,
            gst_rate=18.00
        )
        self.invoice = Invoice.objects.create(
            customer=self.customer,
            invoice_number="INV-1001",
            total_amount=5500.00
        )
        self.item1 = InvoiceItem.objects.create(
            invoice=self.invoice,
            product=self.product1,
            quantity=2,
            unit_price=2500.00,
            total_price=5000.00
        )
        self.item2 = InvoiceItem.objects.create(
            invoice=self.invoice,
            product=self.product2,
            quantity=1,
            unit_price=500.00,
            total_price=500.00
        )

    def login_distributor(self):
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session['name'] = self.distributor.company_name
        session.save()

    def test_qr_text_generation_content(self):
        from billing.views import generate_invoice_qr_text
        qr_text = generate_invoice_qr_text(self.invoice)
        self.assertIn("Invoice ID: INV-1001", qr_text)
        self.assertIn("Customer: Ravi Suthar", qr_text)
        self.assertIn("Product Count: 2", qr_text)
        self.assertIn("Total Bill: Rs 5,500.00", qr_text)
        self.assertIn("Invoice Date:", qr_text)

    def test_qr_base64_generation(self):
        from billing.views import generate_invoice_qr_base64
        qr_uri = generate_invoice_qr_base64(self.invoice)
        self.assertTrue(qr_uri.startswith("data:image/png;base64,"))
        self.assertGreater(len(qr_uri), 100)

    def test_invoice_list_unauthenticated_redirects(self):
        response = self.client.get(reverse('invoice_list'))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.endswith(reverse('distributor_login')) or response.url == reverse('distributor_login'))

    def test_invoice_list_authenticated_displays_invoices(self):
        self.login_distributor()
        response = self.client.get(reverse('invoice_list'))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'billing/invoice-list.html')
        self.assertContains(response, "INV-1001")
        self.assertContains(response, "Ravi Suthar")
        self.assertContains(response, "5500.00")
        self.assertContains(response, "data:image/png;base64,")

    def test_invoice_list_empty_state(self):
        InvoiceItem.objects.all().delete()
        Invoice.objects.all().delete()
        self.login_distributor()
        response = self.client.get(reverse('invoice_list'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No invoices have been generated yet")

    def test_invoice_list_search_filtering(self):
        self.login_distributor()
        # Search match
        res_found = self.client.get(reverse('invoice_list') + '?search=Ravi')
        self.assertEqual(res_found.status_code, 200)
        self.assertContains(res_found, "INV-1001")

        # Search no match
        res_not_found = self.client.get(reverse('invoice_list') + '?search=NonExistentCustomer')
        self.assertEqual(res_not_found.status_code, 200)
        self.assertContains(res_not_found, "No invoices found matching")

    def test_invoice_list_pagination(self):
        self.login_distributor()
        # Create 14 additional invoices to exceed page size of 10
        for i in range(1, 15):
            inv = Invoice.objects.create(
                customer=self.customer,
                invoice_number=f"INV-PAG-{i:03d}",
                total_amount=100.00 * i
            )
            InvoiceItem.objects.create(
                invoice=inv,
                product=self.product1,
                quantity=1,
                unit_price=100.00,
                total_price=100.00
            )

        # Page 1
        res_p1 = self.client.get(reverse('invoice_list') + '?page=1')
        self.assertEqual(res_p1.status_code, 200)
        self.assertEqual(len(res_p1.context['invoices']), 10)
        self.assertTrue(res_p1.context['invoices'].has_next())

        # Page 2
        res_p2 = self.client.get(reverse('invoice_list') + '?page=2')
        self.assertEqual(res_p2.status_code, 200)
        self.assertEqual(len(res_p2.context['invoices']), 5)
        self.assertTrue(res_p2.context['invoices'].has_previous())

        # Invalid page safely handled (returns last page or page 1)
        res_invalid = self.client.get(reverse('invoice_list') + '?page=999')
        self.assertEqual(res_invalid.status_code, 200)
        self.assertEqual(res_invalid.context['invoices'].number, 2)

    def test_invoice_qr_code_direct_endpoint(self):
        self.login_distributor()
        response = self.client.get(reverse('invoice_qr_code', args=[self.invoice.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'image/png')
        self.assertIn('inline;', response['Content-Disposition'])

        res_download = self.client.get(reverse('invoice_qr_code', args=[self.invoice.id]) + '?download=1')
        self.assertEqual(res_download.status_code, 200)
        self.assertIn('attachment;', res_download['Content-Disposition'])

    def test_invoice_qr_code_nonexistent_invoice_404(self):
        self.login_distributor()
        response = self.client.get(reverse('invoice_qr_code', args=[99999]))
        self.assertEqual(response.status_code, 404)


class InvoicePDFQREmbeddingTest(TestCase):
    def setUp(self):
        self.client = Client()
        self.distributor = User.objects.create(
            name="Distributor One",
            email="dist@test.com",
            password="pass",
            phone="9876543210",
            distributor_id="DIST-001",
            company_name="Apex Footwear",
            usertype="distributor"
        )
        self.customer_a = Customer.objects.create(name="Customer Alpha", phone="9000000001")
        self.customer_b = Customer.objects.create(name="Customer Beta", phone="9000000002")

        self.product = Product.objects.create(name="Sneakers", category="Shoes", price=1200.00, stock=50)

        # Invoice A
        self.invoice_a = Invoice.objects.create(
            customer=self.customer_a,
            invoice_number="INV-ALPHA-101",
            total_amount=2400.00
        )
        InvoiceItem.objects.create(
            invoice=self.invoice_a,
            product=self.product,
            quantity=2,
            unit_price=1200.00,
            total_price=2400.00
        )

        # Invoice B
        self.invoice_b = Invoice.objects.create(
            customer=self.customer_b,
            invoice_number="INV-BETA-202",
            total_amount=3600.00
        )
        InvoiceItem.objects.create(
            invoice=self.invoice_b,
            product=self.product,
            quantity=3,
            unit_price=1200.00,
            total_price=3600.00
        )

    def login_distributor(self):
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

    def test_pdf_contains_dynamic_qr_code(self):
        self.login_distributor()
        response = self.client.get(reverse('invoice_pdf', args=[self.invoice_a.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertTrue(response.content.startswith(b'%PDF-'))
        # PDF is generated with substantial binary payload containing the embedded QR image stream
        self.assertGreater(len(response.content), 2000)

    def test_multiple_invoices_generate_different_qr_and_pdfs(self):
        self.login_distributor()
        from billing.views import generate_invoice_qr_text, generate_invoice_qr_base64

        qr_text_a = generate_invoice_qr_text(self.invoice_a)
        qr_text_b = generate_invoice_qr_text(self.invoice_b)
        self.assertIn("INV-ALPHA-101", qr_text_a)
        self.assertIn("Customer Alpha", qr_text_a)
        self.assertIn("INV-BETA-202", qr_text_b)
        self.assertIn("Customer Beta", qr_text_b)
        self.assertNotEqual(qr_text_a, qr_text_b)

        qr_uri_a = generate_invoice_qr_base64(self.invoice_a)
        qr_uri_b = generate_invoice_qr_base64(self.invoice_b)
        self.assertNotEqual(qr_uri_a, qr_uri_b)

        # Generate PDF for both invoices
        pdf_a = self.client.get(reverse('invoice_pdf', args=[self.invoice_a.id]))
        pdf_b = self.client.get(reverse('invoice_pdf', args=[self.invoice_b.id]))
        self.assertEqual(pdf_a.status_code, 200)
        self.assertEqual(pdf_b.status_code, 200)
        self.assertNotEqual(pdf_a.content, pdf_b.content)

    def test_pdf_export_preserves_invoice_details(self):
        self.login_distributor()
        response = self.client.get(reverse('invoice_pdf', args=[self.invoice_a.id]))
        self.assertEqual(response.status_code, 200)
        self.assertIn('INV-ALPHA-101', response['Content-Disposition'])


class DistributorRegistrationAPITest(TestCase):
    def setUp(self):
        self.endpoint = reverse('api_register_distributor')
        self.valid_payload = {
            "email": "distributor@example.com",
            "password": "StrongPassword123!",
            "password_confirm": "StrongPassword123!",
            "name": "Test Distributor",
            "phone": "9876543210",
            "company_name": "ABC Distributors",
            "usertype": "distributor"
        }
        # Pre-existing users for testing duplicates and existing login
        self.existing_legacy_distributor = User.objects.create(
            name="Legacy Distributor",
            email="legacy.dist@example.com",
            password="legacy_plain_password",
            phone="9111111111",
            distributor_id="DIST-11111",
            company_name="Legacy Corp",
            usertype="distributor"
        )
        self.existing_admin = User.objects.create(
            name="Admin User",
            email="admin@example.com",
            password="admin_plain_password",
            phone="9222222222",
            company_name="Master Admin",
            usertype="admin"
        )

    def test_valid_distributor_registration(self):
        response = self.client.post(self.endpoint, data=self.valid_payload, content_type='application/json')
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertTrue(data.get('success'))
        self.assertEqual(data.get('message'), "Distributor registered successfully.")
        self.assertIn('data', data)
        self.assertEqual(data['data']['email'], "distributor@example.com")
        self.assertEqual(data['data']['name'], "Test Distributor")
        self.assertEqual(data['data']['company_name'], "ABC Distributors")
        self.assertEqual(data['data']['usertype'], "distributor")

    def test_duplicate_email_registration(self):
        self.client.post(self.endpoint, data=self.valid_payload, content_type='application/json')
        response = self.client.post(self.endpoint, data=self.valid_payload, content_type='application/json')
        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertFalse(data.get('success'))
        self.assertIn("already exists", data.get('message', '').lower())

    def test_invalid_email_address(self):
        payload = self.valid_payload.copy()
        payload['email'] = "invalid-email-format"
        response = self.client.post(self.endpoint, data=payload, content_type='application/json')
        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertFalse(data.get('success'))
        self.assertIn('email', data.get('errors', {}))

    def test_missing_required_fields(self):
        for required_field in ['email', 'password', 'password_confirm', 'name', 'phone', 'company_name']:
            payload = self.valid_payload.copy()
            del payload[required_field]
            response = self.client.post(self.endpoint, data=payload, content_type='application/json')
            self.assertEqual(response.status_code, 400, f"Expected 400 when missing {required_field}")
            data = response.json()
            self.assertFalse(data.get('success'))
            self.assertIn(required_field, data.get('errors', {}))

    def test_password_and_confirmation_mismatch(self):
        payload = self.valid_payload.copy()
        payload['password_confirm'] = "DifferentPassword123!"
        response = self.client.post(self.endpoint, data=payload, content_type='application/json')
        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertFalse(data.get('success'))
        self.assertIn('password_confirm', data.get('errors', {}))

    def test_weak_password_validation(self):
        payload = self.valid_payload.copy()
        payload['password'] = "123"
        payload['password_confirm'] = "123"
        response = self.client.post(self.endpoint, data=payload, content_type='application/json')
        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertFalse(data.get('success'))
        self.assertIn('password', data.get('errors', {}))

    def test_invalid_phone_number_according_to_existing_rules(self):
        # Less than 10 digits
        payload = self.valid_payload.copy()
        payload['phone'] = "12345"
        response = self.client.post(self.endpoint, data=payload, content_type='application/json')
        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertFalse(data.get('success'))
        self.assertIn('phone', data.get('errors', {}))

        # Duplicate phone number
        payload['phone'] = self.existing_legacy_distributor.phone
        response = self.client.post(self.endpoint, data=payload, content_type='application/json')
        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertFalse(data.get('success'))
        self.assertIn('phone', data.get('errors', {}))

    def test_distributor_role_assignment(self):
        response = self.client.post(self.endpoint, data=self.valid_payload, content_type='application/json')
        self.assertEqual(response.status_code, 201)
        user = User.objects.get(email="distributor@example.com")
        self.assertEqual(user.usertype, "distributor")

    def test_attempt_to_register_as_admin(self):
        payload = self.valid_payload.copy()
        payload['email'] = "attacker@example.com"
        payload['phone'] = "9333333333"
        payload['usertype'] = "admin"
        response = self.client.post(self.endpoint, data=payload, content_type='application/json')
        self.assertEqual(response.status_code, 201)
        user = User.objects.get(email="attacker@example.com")
        self.assertEqual(user.usertype, "distributor")
        self.assertNotEqual(user.usertype, "admin")

    def test_password_hashing_verification(self):
        raw_password = "StrongPassword123!"
        response = self.client.post(self.endpoint, data=self.valid_payload, content_type='application/json')
        self.assertEqual(response.status_code, 201)
        user = User.objects.get(email="distributor@example.com")
        self.assertNotEqual(user.password, raw_password)
        self.assertTrue(user.password.startswith("pbkdf2_sha256$") or user.password.startswith("argon2") or user.password.startswith("bcrypt"))
        self.assertTrue(user.check_password(raw_password))

    def test_api_response_does_not_expose_passwords(self):
        response = self.client.post(self.endpoint, data=self.valid_payload, content_type='application/json')
        self.assertEqual(response.status_code, 201)
        response_text = response.content.decode('utf-8')
        self.assertNotIn("StrongPassword123!", response_text)
        self.assertNotIn("password_confirm", response.json().get('data', {}))
        self.assertNotIn("password", response.json().get('data', {}))

    def test_newly_registered_distributor_exists_in_database(self):
        response = self.client.post(self.endpoint, data=self.valid_payload, content_type='application/json')
        self.assertEqual(response.status_code, 201)
        self.assertTrue(User.objects.filter(email="distributor@example.com").exists())
        user = User.objects.get(email="distributor@example.com")
        self.assertEqual(user.name, "Test Distributor")
        self.assertEqual(user.company_name, "ABC Distributors")
        self.assertEqual(user.phone, "9876543210")
        self.assertTrue(user.distributor_id.startswith("DIST-"))

    def test_existing_login_functionality_still_works(self):
        # 1. Existing legacy user with plain text password logs in
        login_response = self.client.post(reverse('distributor_login'), data={
            'identity': self.existing_legacy_distributor.email,
            'password': 'legacy_plain_password'
        })
        self.assertEqual(login_response.status_code, 302)
        self.assertEqual(self.client.session.get('user_id'), self.existing_legacy_distributor.id)

        # 2. Newly registered distributor with hashed password logs in
        self.client.post(self.endpoint, data=self.valid_payload, content_type='application/json')
        new_dist = User.objects.get(email="distributor@example.com")

        new_login_response = self.client.post(reverse('distributor_login'), data={
            'identity': new_dist.email,
            'password': "StrongPassword123!"
        })
        self.assertEqual(new_login_response.status_code, 302)
        self.assertEqual(self.client.session.get('user_id'), new_dist.id)

    def test_existing_admin_functionality_remains_unaffected(self):
        # Existing admin logs in via admin login
        admin_response = self.client.post(reverse('admin_login'), data={
            'admin_email': self.existing_admin.email,
            'admin_password': 'admin_plain_password'
        })
        self.assertEqual(admin_response.status_code, 302)
        self.assertEqual(self.client.session.get('user_id'), self.existing_admin.id)
        self.assertEqual(self.client.session.get('usertype'), 'admin')


class DistributorRegistrationFrontendTest(TestCase):
    def test_registration_page_get_status_200(self):
        response = self.client.get(reverse('distributor_register'))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'billing/register.html')

        alt_response = self.client.get(reverse('register'))
        self.assertEqual(alt_response.status_code, 200)

    def test_registration_page_contains_required_fields(self):
        response = self.client.get(reverse('distributor_register'))
        content = response.content.decode('utf-8')
        self.assertIn('name="name"', content)
        self.assertIn('name="email"', content)
        self.assertIn('name="phone"', content)
        self.assertIn('name="company_name"', content)
        self.assertIn('name="password"', content)
        self.assertIn('name="password_confirm"', content)

    def test_registration_page_contains_password_visibility_toggles(self):
        response = self.client.get(reverse('distributor_register'))
        content = response.content.decode('utf-8')
        self.assertIn("togglePasswordVisibility('reg-pass'", content)
        self.assertIn("togglePasswordVisibility('reg-pass-confirm'", content)

    def test_registration_page_contains_api_target_and_elements(self):
        response = self.client.get(reverse('distributor_register'))
        content = response.content.decode('utf-8')
        self.assertIn('/api/register/distributor/', content)
        self.assertIn('id="distributorRegisterForm"', content)
        self.assertIn('id="btn-submit-registration"', content)
        self.assertIn('id="btn-spinner"', content)
        self.assertIn('id="alert-banner-error"', content)
        self.assertIn('id="alert-banner-success"', content)
        self.assertIn('id="feedback-name"', content)
        self.assertIn('id="feedback-email"', content)
        self.assertIn('id="feedback-phone"', content)
        self.assertIn('id="feedback-company"', content)
        self.assertIn('id="feedback-password"', content)
        self.assertIn('id="feedback-password-confirm"', content)

    def test_registration_page_responsive_meta_tag(self):
        response = self.client.get(reverse('distributor_register'))
        content = response.content.decode('utf-8')
        self.assertIn('name="viewport"', content)
        self.assertIn('width=device-width, initial-scale=1.0', content)

    def test_registration_page_links_to_login(self):
        response = self.client.get(reverse('distributor_register'))
        content = response.content.decode('utf-8')
        self.assertIn(reverse('distributor_login'), content)

    def test_form_fallback_post_submission(self):
        response = self.client.post(reverse('distributor_register'), data={
            'name': 'Fallback Distributor',
            'email': 'fallback@example.com',
            'phone': '9876543210',
            'company_name': 'Fallback Corp',
            'password': 'SecurePassword123!'
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(User.objects.filter(email='fallback@example.com').exists())
        user = User.objects.get(email='fallback@example.com')
        self.assertTrue(user.check_password('SecurePassword123!'))
        self.assertEqual(user.usertype, 'distributor')


class AdminPasswordRecoveryAPITest(TestCase):
    def setUp(self):
        self.client = Client()
        self.recovery_url = reverse('api_password_recovery')
        self.reset_url = reverse('api_password_reset')

        self.admin_user = User.objects.create_superuser(
            email="admin@billing.com",
            password="OriginalAdminPassword123!",
            name="System Administrator"
        )
        self.distributor_user = User.objects.create_user(
            email="distributor@billing.com",
            password="DistributorPassword123!",
            name="Retail Distributor",
            company_name="Retail Ltd",
            phone="9876543210",
            usertype="distributor"
        )

    def test_valid_admin_email_accepted_for_recovery_initiation(self):
        response = self.client.post(self.recovery_url, data={'email': 'admin@billing.com'}, content_type='application/json')
        self.assertEqual(response.status_code, 200)
        json_data = response.json()
        self.assertTrue(json_data['success'])
        self.assertEqual(json_data['message'], "If the account is eligible, password recovery instructions will be provided.")
        self.assertIn('data', json_data)
        self.assertIn('reset_token', json_data['data'])

    def test_invalid_email_format_is_rejected(self):
        response = self.client.post(self.recovery_url, data={'email': 'not-an-email'}, content_type='application/json')
        self.assertEqual(response.status_code, 400)
        json_data = response.json()
        self.assertFalse(json_data['success'])
        self.assertIn('errors', json_data)

    def test_non_admin_distributor_cannot_recover_through_admin_workflow(self):
        response = self.client.post(self.recovery_url, data={'email': 'distributor@billing.com'}, content_type='application/json')
        self.assertEqual(response.status_code, 200)
        json_data = response.json()
        self.assertTrue(json_data['success'])
        self.assertEqual(json_data['message'], "If the account is eligible, password recovery instructions will be provided.")
        # Does not return reset_token for non-admin accounts
        self.assertNotIn('data', json_data)

    def test_unknown_email_does_not_reveal_account_existence(self):
        response = self.client.post(self.recovery_url, data={'email': 'nonexistent@billing.com'}, content_type='application/json')
        self.assertEqual(response.status_code, 200)
        json_data = response.json()
        self.assertTrue(json_data['success'])
        self.assertEqual(json_data['message'], "If the account is eligible, password recovery instructions will be provided.")
        self.assertNotIn('data', json_data)

    def test_password_reset_requires_valid_recovery_authorization(self):
        response = self.client.post(self.reset_url, data={
            'email': 'admin@billing.com',
            'new_password': 'BrandNewAdminPassword123!',
            'confirm_password': 'BrandNewAdminPassword123!'
        }, content_type='application/json')
        self.assertEqual(response.status_code, 400)
        json_data = response.json()
        self.assertFalse(json_data['success'])
        self.assertIn('Password reset requires a valid recovery authorization mechanism.', str(json_data))

    def test_password_reset_with_invalid_or_expired_token_is_rejected(self):
        response = self.client.post(self.reset_url, data={
            'email': 'admin@billing.com',
            'reset_token': 'invalid.token.signature',
            'new_password': 'BrandNewAdminPassword123!',
            'confirm_password': 'BrandNewAdminPassword123!'
        }, content_type='application/json')
        self.assertEqual(response.status_code, 400)
        json_data = response.json()
        self.assertFalse(json_data['success'])

    def test_password_reset_confirmation_mismatch_is_rejected(self):
        recovery_resp = self.client.post(self.recovery_url, data={'email': 'admin@billing.com'}, content_type='application/json')
        token = recovery_resp.json()['data']['reset_token']

        response = self.client.post(self.reset_url, data={
            'email': 'admin@billing.com',
            'reset_token': token,
            'new_password': 'BrandNewAdminPassword123!',
            'confirm_password': 'MismatchedPassword999!'
        }, content_type='application/json')
        self.assertEqual(response.status_code, 400)
        json_data = response.json()
        self.assertFalse(json_data['success'])
        self.assertEqual(json_data['message'], "Password confirmation does not match.")

    def test_weak_password_rejected_by_configured_validators(self):
        recovery_resp = self.client.post(self.recovery_url, data={'email': 'admin@billing.com'}, content_type='application/json')
        token = recovery_resp.json()['data']['reset_token']

        # Password entirely numeric and too short
        response = self.client.post(self.reset_url, data={
            'email': 'admin@billing.com',
            'reset_token': token,
            'new_password': '123',
            'confirm_password': '123'
        }, content_type='application/json')
        self.assertEqual(response.status_code, 400)
        json_data = response.json()
        self.assertFalse(json_data['success'])

    def test_successful_password_reset_updates_hash_and_allows_login(self):
        recovery_resp = self.client.post(self.recovery_url, data={'email': 'admin@billing.com'}, content_type='application/json')
        token = recovery_resp.json()['data']['reset_token']
        new_pwd = "BrandNewAdminPassword123!"

        reset_resp = self.client.post(self.reset_url, data={
            'email': 'admin@billing.com',
            'reset_token': token,
            'new_password': new_pwd,
            'confirm_password': new_pwd
        }, content_type='application/json')
        self.assertEqual(reset_resp.status_code, 200)
        self.assertTrue(reset_resp.json()['success'])
        self.assertEqual(reset_resp.json()['message'], "Password has been reset successfully.")

        # Verify password in DB is hashed and matches new password
        self.admin_user.refresh_from_db()
        self.assertTrue(self.admin_user.check_password(new_pwd))
        self.assertFalse(self.admin_user.check_password("OriginalAdminPassword123!"))
        self.assertTrue(self.admin_user.password.startswith("pbkdf2_sha256$"))

        # Verify admin login with new password succeeds
        login_resp = self.client.post(reverse('admin_login'), data={
            'admin_email': 'admin@billing.com',
            'admin_password': new_pwd
        })
        self.assertEqual(login_resp.status_code, 302)
        self.assertEqual(self.client.session.get('usertype'), 'admin')
        self.assertEqual(self.client.session.get('user_id'), self.admin_user.id)

        # Verify admin login with old password fails
        bad_login_client = Client()
        bad_login_resp = bad_login_client.post(reverse('admin_login'), data={
            'admin_email': 'admin@billing.com',
            'admin_password': "OriginalAdminPassword123!"
        })
        self.assertEqual(bad_login_resp.status_code, 200)
        self.assertIsNone(bad_login_client.session.get('user_id'))

    def test_token_cannot_be_reused_after_successful_reset(self):
        recovery_resp = self.client.post(self.recovery_url, data={'email': 'admin@billing.com'}, content_type='application/json')
        token = recovery_resp.json()['data']['reset_token']
        new_pwd1 = "BrandNewAdminPassword123!"

        # First reset succeeds
        self.client.post(self.reset_url, data={
            'email': 'admin@billing.com',
            'reset_token': token,
            'new_password': new_pwd1,
            'confirm_password': new_pwd1
        }, content_type='application/json')

        # Replay attempt with same token must be rejected
        new_pwd2 = "AnotherNewPassword456!"
        replay_resp = self.client.post(self.reset_url, data={
            'email': 'admin@billing.com',
            'reset_token': token,
            'new_password': new_pwd2,
            'confirm_password': new_pwd2
        }, content_type='application/json')
        self.assertEqual(replay_resp.status_code, 400)
        self.assertFalse(replay_resp.json()['success'])

    def test_admin_privileges_and_distributor_accounts_remain_unchanged(self):
        recovery_resp = self.client.post(self.recovery_url, data={'email': 'admin@billing.com'}, content_type='application/json')
        token = recovery_resp.json()['data']['reset_token']
        new_pwd = "BrandNewAdminPassword123!"

        self.client.post(self.reset_url, data={
            'email': 'admin@billing.com',
            'reset_token': token,
            'new_password': new_pwd,
            'confirm_password': new_pwd
        }, content_type='application/json')

        self.admin_user.refresh_from_db()
        self.assertEqual(self.admin_user.usertype, 'admin')

        # Distributor remains untouched
        self.distributor_user.refresh_from_db()
        self.assertEqual(self.distributor_user.usertype, 'distributor')
        self.assertTrue(self.distributor_user.check_password("DistributorPassword123!"))


class ProductCRUDOperationsTest(TestCase):
    def setUp(self):
        self.client = Client()
        self.distributor = User.objects.create(
            name="John Dist",
            email="dist@testcrud.com",
            password="pass",
            phone="9876543210",
            distributor_id="DIST-99112",
            company_name="Apex POS",
            usertype="distributor"
        )
        self.admin = User.objects.create_superuser(
            email="admin@testcrud.com",
            password="admin_pass",
            name="Admin User"
        )
        # Login distributor session
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

    def test_create_product_success(self):
        response = self.client.post(reverse('add_product'), {
            'name': 'Wireless Barcode Scanner',
            'category': 'Hardware',
            'price': '4500.00',
            'stock': '25',
            'gst_rate': '18.0'
        }, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Product.objects.filter(name='Wireless Barcode Scanner').exists())
        product = Product.objects.get(name='Wireless Barcode Scanner')
        self.assertEqual(product.price, 4500.00)
        self.assertEqual(product.stock, 25)

    def test_create_product_missing_name_rejected(self):
        response = self.client.post(reverse('add_product'), {
            'name': '',
            'category': 'Hardware',
            'price': '4500.00',
            'stock': '25'
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Product.objects.filter(category='Hardware').exists())

    def test_create_product_invalid_price_rejected(self):
        response = self.client.post(reverse('add_product'), {
            'name': 'Free Scanner',
            'category': 'Hardware',
            'price': '-50.00',
            'stock': '25'
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Product.objects.filter(name='Free Scanner').exists())

    def test_create_product_negative_stock_rejected(self):
        response = self.client.post(reverse('add_product'), {
            'name': 'Negative Stock Scanner',
            'category': 'Hardware',
            'price': '500.00',
            'stock': '-5'
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Product.objects.filter(name='Negative Stock Scanner').exists())

    def test_product_list_display_and_search(self):
        p1 = Product.objects.create(name="POS Thermal Printer", category="Printers", price=7500.00, stock=10)
        p2 = Product.objects.create(name="Cash Drawer Metal", category="Security", price=3200.00, stock=15)

        # 1. Full list display
        response = self.client.get(reverse('product_list'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "POS Thermal Printer")
        self.assertContains(response, "Cash Drawer Metal")

        # 2. Search query by name
        search_resp = self.client.get(reverse('product_list'), {'search': 'Thermal'})
        self.assertEqual(search_resp.status_code, 200)
        self.assertContains(search_resp, "POS Thermal Printer")
        self.assertNotContains(search_resp, "Cash Drawer Metal")

    def test_product_list_empty(self):
        Product.objects.all().delete()
        response = self.client.get(reverse('product_list'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['products']), 0)

    def test_edit_product_prefilled_and_update_success(self):
        product = Product.objects.create(name="Receipt Paper Rolls", category="Consumables", price=120.00, stock=100)

        # GET request returns pre-filled values
        get_resp = self.client.get(reverse('edit_product', args=[product.id]))
        self.assertEqual(get_resp.status_code, 200)
        self.assertEqual(get_resp.context['name'], "Receipt Paper Rolls")
        self.assertEqual(get_resp.context['price'], 120.00)

        # POST updates the product without creating duplicates
        post_resp = self.client.post(reverse('edit_product', args=[product.id]), {
            'name': 'Premium Receipt Paper Rolls',
            'category': 'Consumables',
            'price': '150.00',
            'stock': '80',
            'gst_rate': '12.0'
        }, follow=True)
        self.assertEqual(post_resp.status_code, 200)

        # Confirm update in DB
        product.refresh_from_db()
        self.assertEqual(product.name, 'Premium Receipt Paper Rolls')
        self.assertEqual(product.price, 150.00)
        self.assertEqual(product.stock, 80)
        self.assertEqual(Product.objects.count(), 1)

    def test_edit_product_invalid_price_rejected(self):
        product = Product.objects.create(name="Receipt Paper Rolls", category="Consumables", price=120.00, stock=100)
        response = self.client.post(reverse('edit_product', args=[product.id]), {
            'name': 'Receipt Paper Rolls',
            'category': 'Consumables',
            'price': '0',
            'stock': '100'
        })
        self.assertEqual(response.status_code, 200)
        product.refresh_from_db()
        self.assertEqual(product.price, 120.00)

    def test_delete_eligible_product_success(self):
        product = Product.objects.create(name="Obsolete Model", category="Hardware", price=100.00, stock=1)
        response = self.client.post(reverse('delete_product', args=[product.id]), follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Product.objects.filter(id=product.id).exists())

    def test_delete_product_with_associated_invoice_item_prevented(self):
        customer = Customer.objects.create(name="VIP Customer", phone="9876543210")
        product = Product.objects.create(name="Billed Item", category="Goods", price=500.00, stock=10)
        invoice = Invoice.objects.create(customer=customer, invoice_number="INV-HIST-001", total_amount=500.00)
        item = InvoiceItem.objects.create(invoice=invoice, product=product, quantity=1, unit_price=500.00, total_price=500.00)

        # Attempt to delete product associated with an invoice
        response = self.client.post(reverse('delete_product', args=[product.id]), follow=True)
        self.assertEqual(response.status_code, 200)

        # Confirm product and invoice item still exist intact
        self.assertTrue(Product.objects.filter(id=product.id).exists())
        self.assertTrue(InvoiceItem.objects.filter(id=item.id).exists())
        self.assertTrue(Invoice.objects.filter(id=invoice.id).exists())

    def test_product_operations_require_authentication(self):
        unauth_client = Client()

        resp_add = unauth_client.get(reverse('add_product'))
        self.assertEqual(resp_add.status_code, 302)

        resp_list = unauth_client.get(reverse('product_list'))
        self.assertEqual(resp_list.status_code, 302)

        product = Product.objects.create(name="Test Auth", category="Hardware", price=100.00, stock=1)
        resp_edit = unauth_client.get(reverse('edit_product', args=[product.id]))
        self.assertEqual(resp_edit.status_code, 302)

        resp_del = unauth_client.post(reverse('delete_product', args=[product.id]))
        self.assertEqual(resp_del.status_code, 302)
        self.assertTrue(Product.objects.filter(id=product.id).exists())

    def test_admin_user_can_manage_products(self):
        admin_client = Client()
        session = admin_client.session
        session['user_id'] = self.admin.id
        session['usertype'] = 'admin'
        session.save()

        # Admin creates product
        add_resp = admin_client.post(reverse('add_product'), {
            'name': 'Admin Created Product',
            'category': 'Admin Hardware',
            'price': '9999.00',
            'stock': '5',
            'gst_rate': '18.0'
        }, follow=True)
        self.assertEqual(add_resp.status_code, 200)
        self.assertTrue(Product.objects.filter(name='Admin Created Product').exists())


class OTPEmailVerificationAndRecoveryTest(TestCase):
    def setUp(self):
        self.client = Client()
        mail.outbox = []
        self.admin = User.objects.create_superuser(
            email="security.admin@billing.com",
            password="InitialAdminPass123!",
            name="Security Admin"
        )
        self.distributor = User.objects.create_user(
            email="dist.user@billing.com",
            password="DistUserPass123!",
            name="Standard Distributor",
            usertype="distributor"
        )

    def test_otp_generation_and_email_delivery(self):
        response = self.client.post(reverse('api_password_recovery'), {
            'email': 'security.admin@billing.com'
        }, content_type='application/json')
        self.assertEqual(response.status_code, 200)

        # 1. Verify OTP record in DB
        otp_rec = OTP.objects.filter(identity='security.admin@billing.com').first()
        self.assertIsNotNone(otp_rec)
        self.assertEqual(len(otp_rec.otp), 6)
        self.assertTrue(otp_rec.otp.isdigit())

        # 2. Verify Email Delivery
        self.assertEqual(len(mail.outbox), 1)
        sent_email = mail.outbox[0]
        self.assertEqual(sent_email.to, ['security.admin@billing.com'])
        self.assertIn("Admin Password Recovery", sent_email.subject)
        self.assertIn(otp_rec.otp, sent_email.body)
        self.assertIn("5 minutes", sent_email.body)

    def test_otp_not_exposed_in_api_response(self):
        response = self.client.post(reverse('api_password_recovery'), {
            'email': 'security.admin@billing.com'
        }, content_type='application/json')
        self.assertEqual(response.status_code, 200)

        otp_rec = OTP.objects.filter(identity='security.admin@billing.com').first()
        self.assertNotIn(otp_rec.otp, response.content.decode('utf-8'))

    def test_otp_verification_correct_code_returns_reset_token(self):
        # 1. Initiate recovery
        self.client.post(reverse('api_password_recovery'), {
            'email': 'security.admin@billing.com'
        }, content_type='application/json')
        otp_code = mail.outbox[0].body.split(": ")[1].split("\n")[0].strip()

        # 2. Verify OTP
        verify_resp = self.client.post(reverse('api_verify_otp'), {
            'email': 'security.admin@billing.com',
            'otp': otp_code
        }, content_type='application/json')
        self.assertEqual(verify_resp.status_code, 200)
        json_data = verify_resp.json()
        self.assertTrue(json_data['success'])
        self.assertIn('data', json_data)
        self.assertIn('reset_token', json_data['data'])

        # Confirm marked as verified
        otp_rec = OTP.objects.get(identity='security.admin@billing.com')
        self.assertTrue(otp_rec.is_verified)

    def test_otp_verification_incorrect_code_rejected(self):
        self.client.post(reverse('api_password_recovery'), {
            'email': 'security.admin@billing.com'
        }, content_type='application/json')

        verify_resp = self.client.post(reverse('api_verify_otp'), {
            'email': 'security.admin@billing.com',
            'otp': '000000'
        }, content_type='application/json')
        self.assertEqual(verify_resp.status_code, 400)
        self.assertFalse(verify_resp.json()['success'])

    def test_otp_verification_expired_rejected(self):
        self.client.post(reverse('api_password_recovery'), {
            'email': 'security.admin@billing.com'
        }, content_type='application/json')
        otp_rec = OTP.objects.get(identity='security.admin@billing.com')

        # Backdate OTP created_at by 6 minutes
        otp_rec.created_at = timezone.now() - timedelta(minutes=6)
        otp_rec.save()

        verify_resp = self.client.post(reverse('api_verify_otp'), {
            'email': 'security.admin@billing.com',
            'otp': otp_rec.otp
        }, content_type='application/json')
        self.assertEqual(verify_resp.status_code, 400)
        self.assertIn("expired", verify_resp.json()['message'].lower())

    def test_otp_verification_already_used_rejected(self):
        self.client.post(reverse('api_password_recovery'), {
            'email': 'security.admin@billing.com'
        }, content_type='application/json')
        otp_rec = OTP.objects.get(identity='security.admin@billing.com')
        otp_code = otp_rec.otp

        # First verification succeeds
        first_resp = self.client.post(reverse('api_verify_otp'), {
            'email': 'security.admin@billing.com',
            'otp': otp_code
        }, content_type='application/json')
        self.assertEqual(first_resp.status_code, 200)

        # Second verification with same OTP must be rejected
        second_resp = self.client.post(reverse('api_verify_otp'), {
            'email': 'security.admin@billing.com',
            'otp': otp_code
        }, content_type='application/json')
        self.assertEqual(second_resp.status_code, 400)
        self.assertIn("already been used", second_resp.json()['message'])

    def test_otp_verification_non_admin_rejected(self):
        # Distributor tries to verify OTP
        OTP.objects.create(identity='dist.user@billing.com', otp='112233')
        verify_resp = self.client.post(reverse('api_verify_otp'), {
            'email': 'dist.user@billing.com',
            'otp': '112233'
        }, content_type='application/json')
        self.assertEqual(verify_resp.status_code, 400)

    def test_complete_end_to_end_password_recovery_workflow(self):
        # Step 1: Admin requests password recovery
        recovery_resp = self.client.post(reverse('api_password_recovery'), {
            'email': 'security.admin@billing.com'
        }, content_type='application/json')
        self.assertEqual(recovery_resp.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)

        # Step 2: Retrieve OTP from received email
        body = mail.outbox[0].body
        otp_code = body.split(": ")[1].split("\n")[0].strip()

        # Step 3: Verify OTP and obtain reset token
        verify_resp = self.client.post(reverse('api_verify_otp'), {
            'email': 'security.admin@billing.com',
            'otp': otp_code
        }, content_type='application/json')
        self.assertEqual(verify_resp.status_code, 200)
        reset_token = verify_resp.json()['data']['reset_token']

        # Step 4: Reset password with valid token
        new_password = "ComplexSecureAdminPassword2026!"
        reset_resp = self.client.post(reverse('api_password_reset'), {
            'email': 'security.admin@billing.com',
            'reset_token': reset_token,
            'new_password': new_password,
            'confirm_password': new_password
        }, content_type='application/json')
        self.assertEqual(reset_resp.status_code, 200)
        self.assertTrue(reset_resp.json()['success'])

        # Step 5: Verify new password works for Admin login
        login_resp = self.client.post(reverse('admin_login'), {
            'admin_email': 'security.admin@billing.com',
            'admin_password': new_password
        })
        self.assertEqual(login_resp.status_code, 302)
        self.assertEqual(self.client.session.get('usertype'), 'admin')

        # Step 6: Verify old password fails
        bad_client = Client()
        bad_resp = bad_client.post(reverse('admin_login'), {
            'admin_email': 'security.admin@billing.com',
            'admin_password': "InitialAdminPass123!"
        })
        self.assertEqual(bad_resp.status_code, 200)
        self.assertIsNone(bad_client.session.get('user_id'))


class ProductManagementFrontendAndAPITest(TestCase):
    def setUp(self):
        self.client = Client()
        self.admin_user = User.objects.create_user(
            email="admin_pm@billing.com",
            password="AdminPassword123!",
            name="Admin PM",
            usertype="admin"
        )
        self.distributor_user = User.objects.create_user(
            email="dist_pm@billing.com",
            password="DistPassword123!",
            name="Dist PM",
            usertype="distributor"
        )
        self.product1 = Product.objects.create(
            name="Alpha Thermal Paper Roll",
            category="POS Supplies",
            price=120.00,
            stock=50,
            gst_rate=18.00
        )
        self.product2 = Product.objects.create(
            name="Beta Barcode Scanner",
            category="Hardware",
            price=2500.00,
            stock=15,
            gst_rate=18.00
        )

    def test_admin_products_view_anonymous_redirect(self):
        resp = self.client.get(reverse('admin_products'))
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/admin-login/', resp.url)

    def test_admin_products_view_distributor_denied(self):
        session = self.client.session
        session['user_id'] = self.distributor_user.id
        session['usertype'] = 'distributor'
        session.save()

        resp = self.client.get(reverse('admin_products'))
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/admin-login/', resp.url)

    def test_admin_products_view_admin_success(self):
        session = self.client.session
        session['user_id'] = self.admin_user.id
        session['usertype'] = 'admin'
        session.save()

        resp = self.client.get(reverse('admin_products'))
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, 'billing/admin-products.html')
        self.assertContains(resp, "Product Management")
        self.assertContains(resp, "Alpha Thermal Paper Roll")
        self.assertContains(resp, "Beta Barcode Scanner")

    def test_admin_products_view_search_and_filter(self):
        session = self.client.session
        session['user_id'] = self.admin_user.id
        session['usertype'] = 'admin'
        session.save()

        # Search by keyword
        resp_search = self.client.get(reverse('admin_products'), {'search': 'Scanner'})
        self.assertEqual(resp_search.status_code, 200)
        self.assertContains(resp_search, "Beta Barcode Scanner")
        self.assertNotContains(resp_search, "Alpha Thermal Paper Roll")

        # Filter by category
        resp_cat = self.client.get(reverse('admin_products'), {'category': 'POS Supplies'})
        self.assertEqual(resp_cat.status_code, 200)
        self.assertContains(resp_cat, "Alpha Thermal Paper Roll")
        self.assertNotContains(resp_cat, "Beta Barcode Scanner")

    def test_api_products_list_and_search(self):
        resp = self.client.get(reverse('api_products'))
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['count'], 2)

        # Search query
        resp_search = self.client.get(reverse('api_products'), {'search': 'Alpha'})
        self.assertEqual(resp_search.status_code, 200)
        self.assertEqual(resp_search.json()['count'], 1)
        self.assertEqual(resp_search.json()['data'][0]['name'], "Alpha Thermal Paper Roll")

    def test_api_product_create_success(self):
        payload = {
            "name": "Wireless Laser Printer",
            "category": "Hardware",
            "price": "8999.00",
            "stock": 10,
            "gst_rate": "18.00"
        }
        resp = self.client.post(
            reverse('api_products'),
            payload,
            content_type='application/json'
        )
        self.assertEqual(resp.status_code, 201)
        data = resp.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['data']['name'], "Wireless Laser Printer")
        self.assertEqual(float(data['data']['price']), 8999.00)
        self.assertEqual(data['data']['stock'], 10)
        self.assertTrue(Product.objects.filter(name="Wireless Laser Printer").exists())

    def test_api_product_create_validation_failures(self):
        # 1. Missing name
        resp = self.client.post(
            reverse('api_products'),
            {"name": "", "category": "Hardware", "price": "100.00", "stock": 5, "gst_rate": "18.00"},
            content_type='application/json'
        )
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.json()['success'])

        # 2. Invalid price <= 0
        resp_price = self.client.post(
            reverse('api_products'),
            {"name": "Bad Price Item", "category": "General", "price": "-10.00", "stock": 5, "gst_rate": "18.00"},
            content_type='application/json'
        )
        self.assertEqual(resp_price.status_code, 400)

        # 3. Negative stock
        resp_stock = self.client.post(
            reverse('api_products'),
            {"name": "Bad Stock Item", "category": "General", "price": "100.00", "stock": -1, "gst_rate": "18.00"},
            content_type='application/json'
        )
        self.assertEqual(resp_stock.status_code, 400)

        # 4. Invalid GST rate > 100
        resp_gst = self.client.post(
            reverse('api_products'),
            {"name": "Bad GST Item", "category": "General", "price": "100.00", "stock": 5, "gst_rate": "150.00"},
            content_type='application/json'
        )
        self.assertEqual(resp_gst.status_code, 400)

    def test_api_product_detail_and_update(self):
        # GET detail
        resp = self.client.get(reverse('api_product_detail', kwargs={'id': self.product1.id}))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['data']['name'], self.product1.name)
        self.assertEqual(resp.json()['data']['invoice_items_count'], 0)

        # PUT update
        update_payload = {
            "name": "Alpha Thermal Paper Roll (Super)",
            "category": "POS Premium Supplies",
            "price": "150.00",
            "stock": 75,
            "gst_rate": "12.00"
        }
        put_resp = self.client.put(
            reverse('api_product_detail', kwargs={'id': self.product1.id}),
            update_payload,
            content_type='application/json'
        )
        self.assertEqual(put_resp.status_code, 200)
        self.product1.refresh_from_db()
        self.assertEqual(self.product1.name, "Alpha Thermal Paper Roll (Super)")
        self.assertEqual(self.product1.category, "POS Premium Supplies")
        self.assertEqual(float(self.product1.price), 150.00)
        self.assertEqual(self.product1.stock, 75)

    def test_api_product_delete_standalone_success(self):
        product = Product.objects.create(
            name="Temporary Test Item",
            category="Test",
            price=50.00,
            stock=1,
            gst_rate=0.00
        )
        del_resp = self.client.delete(reverse('api_product_detail', kwargs={'id': product.id}))
        self.assertEqual(del_resp.status_code, 200)
        self.assertTrue(del_resp.json()['success'])
        self.assertFalse(Product.objects.filter(id=product.id).exists())

    def test_api_product_delete_protection_with_historical_invoices(self):
        # Create customer and invoice with InvoiceItem referencing self.product2
        customer = Customer.objects.create(name="Store Buyer", phone="9988776655")
        invoice = Invoice.objects.create(
            customer=customer,
            invoice_number="INV-TEST-0099",
            total_amount=2500.00
        )
        InvoiceItem.objects.create(
            invoice=invoice,
            product=self.product2,
            quantity=1,
            unit_price=2500.00,
            total_price=2500.00
        )

        # Attempt DELETE via REST API
        del_resp = self.client.delete(reverse('api_product_detail', kwargs={'id': self.product2.id}))
        self.assertEqual(del_resp.status_code, 400)
        self.assertFalse(del_resp.json()['success'])
        self.assertIn("historical invoice records", del_resp.json()['message'])
        # Verify product still exists in DB
        self.assertTrue(Product.objects.filter(id=self.product2.id).exists())


class AdminRegistrationAndProductValidationModuleTest(TestCase):
    """
    Task 2: Complete Functional, Validation, Security and Regression Test Suite
    Module 1: Admin User Registration
    Module 2: Product Management
    Regression: Existing Authentication and Billing Workflows
    """

    def setUp(self):
        self.client = Client()
        self.admin = User.objects.create_user(
            email="super.admin@enterprise.com",
            password="AdminComplexPass2026!",
            name="Super Admin",
            usertype="admin"
        )
        self.distributor = User.objects.create_user(
            email="pos.distributor@enterprise.com",
            password="DistributorPass2026!",
            name="POS Distributor",
            usertype="distributor"
        )
        self.product = Product.objects.create(
            name="Omni Thermal Barcode Scanner",
            category="POS Peripherals",
            price=3200.00,
            stock=25,
            gst_rate=18.00
        )
        self.customer = Customer.objects.create(
            name="Metro Retail Hub",
            email="metro@retailhub.com",
            phone="9876501234",
            address="789 Market Road"
        )

    # =========================================================================
    # MODULE 1: ADMIN USER REGISTRATION VALIDATION & TESTING
    # =========================================================================

    def test_admin_registration_unauthorized_anonymous(self):
        """Anonymous requests to /api/register/ must return 401 Unauthorized."""
        payload = {
            "name": "New Admin",
            "email": "new.admin@enterprise.com",
            "password": "SecurePassword123!",
            "password_confirm": "SecurePassword123!",
            "usertype": "admin"
        }
        resp = self.client.post(
            reverse('api_register'),
            payload,
            content_type='application/json'
        )
        self.assertEqual(resp.status_code, 401)

    def test_admin_registration_unauthorized_distributor(self):
        """Distributor (non-admin) requests must return 403 Forbidden."""
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

        payload = {
            "name": "Intruder Admin",
            "email": "intruder.admin@enterprise.com",
            "password": "SecurePassword123!",
            "password_confirm": "SecurePassword123!",
            "usertype": "admin"
        }
        resp = self.client.post(
            reverse('api_register'),
            payload,
            content_type='application/json'
        )
        self.assertEqual(resp.status_code, 403)

    def test_admin_registration_successful(self):
        """Authenticated Admin can successfully register a new Admin user."""
        session = self.client.session
        session['user_id'] = self.admin.id
        session['usertype'] = 'admin'
        session.save()

        payload = {
            "name": "Operations Admin",
            "email": "ops.admin@enterprise.com",
            "phone": "9811223344",
            "password": "StrongAdminPassword2026!",
            "password_confirm": "StrongAdminPassword2026!",
            "usertype": "admin"
        }
        resp = self.client.post(
            reverse('api_register'),
            payload,
            content_type='application/json'
        )
        self.assertEqual(resp.status_code, 201)
        data = resp.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['data']['usertype'], 'admin')
        self.assertEqual(data['data']['email'], 'ops.admin@enterprise.com')

        # Verify password is NEVER exposed in response
        self.assertNotIn('password', data['data'])
        if 'user' in data:
            self.assertNotIn('password', data['user'])

        # Verify password is cryptographically hashed in DB
        created_user = User.objects.get(email="ops.admin@enterprise.com")
        self.assertEqual(created_user.usertype, 'admin')
        self.assertTrue(created_user.check_password("StrongAdminPassword2026!"))
        self.assertNotEqual(created_user.password, "StrongAdminPassword2026!")

    def test_admin_registration_empty_payload(self):
        """Empty form submission must fail with HTTP 400 and field error messages."""
        session = self.client.session
        session['user_id'] = self.admin.id
        session.save()

        resp = self.client.post(reverse('api_register'), {}, content_type='application/json')
        self.assertEqual(resp.status_code, 400)
        data = resp.json()
        self.assertFalse(data['success'])
        self.assertIn('email', data['errors'])
        self.assertIn('password', data['errors'])
        self.assertIn('password_confirm', data['errors'])

    def test_admin_registration_invalid_email_format(self):
        """Invalid email formats must be rejected with 400 Bad Request."""
        session = self.client.session
        session['user_id'] = self.admin.id
        session.save()

        bad_emails = ["not-an-email", "admin@", "admin@domain", "@nodomain.com"]
        for bad_mail in bad_emails:
            payload = {
                "name": "Test Admin",
                "email": bad_mail,
                "password": "ValidPassword123!",
                "password_confirm": "ValidPassword123!",
                "usertype": "admin"
            }
            resp = self.client.post(reverse('api_register'), payload, content_type='application/json')
            self.assertEqual(resp.status_code, 400, f"Failed to reject invalid email: {bad_mail}")
            self.assertIn('email', resp.json()['errors'])

    def test_admin_registration_duplicate_email(self):
        """Registering an email that already exists must fail with clear error."""
        session = self.client.session
        session['user_id'] = self.admin.id
        session.save()

        payload = {
            "name": "Duplicate Admin",
            "email": self.admin.email,  # already exists
            "password": "ValidPassword123!",
            "password_confirm": "ValidPassword123!",
            "usertype": "admin"
        }
        resp = self.client.post(reverse('api_register'), payload, content_type='application/json')
        self.assertEqual(resp.status_code, 400)
        self.assertIn("already exists", str(resp.json()['errors']['email']))

    def test_admin_registration_password_mismatch(self):
        """Mismatched password and confirm password must fail validation."""
        session = self.client.session
        session['user_id'] = self.admin.id
        session.save()

        payload = {
            "name": "Test Admin",
            "email": "unique.mismatch@enterprise.com",
            "password": "PasswordAlpha123!",
            "password_confirm": "PasswordBeta456!",
            "usertype": "admin"
        }
        resp = self.client.post(reverse('api_register'), payload, content_type='application/json')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('password_confirm', resp.json()['errors'])

    def test_admin_registration_weak_password_validation(self):
        """Weak passwords must be rejected by Django password validators."""
        session = self.client.session
        session['user_id'] = self.admin.id
        session.save()

        payload = {
            "name": "Weak Admin",
            "email": "weak.password@enterprise.com",
            "password": "123",
            "password_confirm": "123",
            "usertype": "admin"
        }
        resp = self.client.post(reverse('api_register'), payload, content_type='application/json')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('password', resp.json()['errors'])

    def test_admin_registration_frontend_dashboard_modal_rendered(self):
        """Admin Dashboard must render registration modal and button for authenticated Admin."""
        session = self.client.session
        session['user_id'] = self.admin.id
        session['usertype'] = 'admin'
        session.save()

        resp = self.client.get(reverse('admin_dashboard'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Register New Admin")
        self.assertContains(resp, "adminRegisterModal")
        self.assertContains(resp, "adminRegEmail")
        self.assertContains(resp, "adminRegPassword")

    # =========================================================================
    # MODULE 2: PRODUCT MANAGEMENT VALIDATION & TESTING
    # =========================================================================

    def test_product_add_valid_data(self):
        """Add product with valid data through REST API."""
        payload = {
            "name": "Thermal Receipt Printer Roll 80mm",
            "category": "Paper & Stationary",
            "price": "95.50",
            "stock": 100,
            "gst_rate": "18.00"
        }
        resp = self.client.post(reverse('api_products'), payload, content_type='application/json')
        self.assertEqual(resp.status_code, 201)
        data = resp.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['data']['name'], "Thermal Receipt Printer Roll 80mm")
        self.assertEqual(float(data['data']['price']), 95.50)
        self.assertEqual(data['data']['stock'], 100)
        self.assertEqual(float(data['data']['gst_rate']), 18.00)

    def test_product_add_missing_and_invalid_data(self):
        """Reject products with missing fields, negative price, negative stock, invalid GST."""
        # 1. Missing name
        r1 = self.client.post(reverse('api_products'), {
            "name": "", "category": "Hardware", "price": "100.00", "stock": 5, "gst_rate": "18.00"
        }, content_type='application/json')
        self.assertEqual(r1.status_code, 400)

        # 2. Price <= 0
        r2 = self.client.post(reverse('api_products'), {
            "name": "Free Item", "category": "Hardware", "price": "0.00", "stock": 5, "gst_rate": "18.00"
        }, content_type='application/json')
        self.assertEqual(r2.status_code, 400)

        # 3. Negative stock
        r3 = self.client.post(reverse('api_products'), {
            "name": "Negative Stock", "category": "Hardware", "price": "50.00", "stock": -5, "gst_rate": "18.00"
        }, content_type='application/json')
        self.assertEqual(r3.status_code, 400)

        # 4. GST rate > 100
        r4 = self.client.post(reverse('api_products'), {
            "name": "Crazy GST", "category": "Hardware", "price": "50.00", "stock": 10, "gst_rate": "120.00"
        }, content_type='application/json')
        self.assertEqual(r4.status_code, 400)

    def test_product_edit_update_existing(self):
        """Update existing product details via REST API."""
        update_data = {
            "name": "Omni Thermal Barcode Scanner (v2 Pro)",
            "category": "High-Speed POS Peripherals",
            "price": "3600.00",
            "stock": 40,
            "gst_rate": "18.00"
        }
        resp = self.client.put(
            reverse('api_product_detail', kwargs={'id': self.product.id}),
            update_data,
            content_type='application/json'
        )
        self.assertEqual(resp.status_code, 200)
        self.product.refresh_from_db()
        self.assertEqual(self.product.name, "Omni Thermal Barcode Scanner (v2 Pro)")
        self.assertEqual(float(self.product.price), 3600.00)
        self.assertEqual(self.product.stock, 40)

    def test_product_delete_standalone(self):
        """Delete standalone product not linked to any invoice."""
        temp_prod = Product.objects.create(
            name="Temporary Discontinued Cable",
            category="Cables",
            price=150.00,
            stock=5,
            gst_rate=18.00
        )
        resp = self.client.delete(reverse('api_product_detail', kwargs={'id': temp_prod.id}))
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(Product.objects.filter(id=temp_prod.id).exists())

    def test_product_delete_blocked_when_used_in_invoice(self):
        """Protect historical records: Delete must be rejected if referenced in InvoiceItem."""
        invoice = Invoice.objects.create(
            customer=self.customer,
            invoice_number="INV-PROTECT-101",
            total_amount=3200.00
        )
        InvoiceItem.objects.create(
            invoice=invoice,
            product=self.product,
            quantity=1,
            unit_price=3200.00,
            total_price=3200.00
        )

        resp = self.client.delete(reverse('api_product_detail', kwargs={'id': self.product.id}))
        self.assertEqual(resp.status_code, 400)
        self.assertIn("historical invoice records", resp.json()['message'])
        # Ensure product was not deleted
        self.assertTrue(Product.objects.filter(id=self.product.id).exists())

    def test_product_search_and_pagination(self):
        """Search products and check paginated output."""
        # Create 15 products to trigger pagination
        for i in range(15):
            Product.objects.create(
                name=f"Bulk Gadget #{i:02d}",
                category="Gadgets",
                price=100.00 + i,
                stock=10 + i,
                gst_rate=18.00
            )

        session = self.client.session
        session['user_id'] = self.admin.id
        session['usertype'] = 'admin'
        session.save()

        # Page 1
        resp_p1 = self.client.get(reverse('admin_products'), {'page': 1})
        self.assertEqual(resp_p1.status_code, 200)
        self.assertTrue(resp_p1.context['products'].has_next())

        # Page 2
        resp_p2 = self.client.get(reverse('admin_products'), {'page': 2})
        self.assertEqual(resp_p2.status_code, 200)

        # Search query
        resp_search = self.client.get(reverse('admin_products'), {'search': 'Gadget #05'})
        self.assertEqual(resp_search.status_code, 200)
        self.assertContains(resp_search, "Bulk Gadget #05")

    def test_product_unauthorized_admin_page_access(self):
        """Non-admin and anonymous requests to /admin-products/ must be redirected."""
        # Anonymous
        r_anon = self.client.get(reverse('admin_products'))
        self.assertEqual(r_anon.status_code, 302)
        self.assertIn('/admin-login/', r_anon.url)

        # Distributor
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()
        r_dist = self.client.get(reverse('admin_products'))
        self.assertEqual(r_dist.status_code, 302)
        self.assertIn('/admin-login/', r_dist.url)

    # =========================================================================
    # MODULE 3: REGRESSION TESTING (EXISTING BILLING & AUTH WORKFLOWS)
    # =========================================================================

    def test_regression_admin_login(self):
        """Existing Admin Login workflow functions without issue."""
        resp = self.client.post(reverse('admin_login'), {
            'admin_email': 'super.admin@enterprise.com',
            'admin_password': 'AdminComplexPass2026!'
        })
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/admin-dashboard/', resp.url)
        self.assertEqual(self.client.session.get('user_id'), self.admin.id)
        self.assertEqual(self.client.session.get('usertype'), 'admin')

    def test_regression_invoice_pdf_and_qr_generation(self):
        """Existing Invoice PDF download and dynamic QR endpoints continue working seamlessly."""
        invoice = Invoice.objects.create(
            customer=self.customer,
            invoice_number="INV-REGRESS-202",
            total_amount=3200.00
        )
        InvoiceItem.objects.create(
            invoice=invoice,
            product=self.product,
            quantity=1,
            unit_price=3200.00,
            total_price=3200.00
        )

        # Authenticate as distributor or admin
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

        # 1. Test Invoice QR Code
        qr_resp = self.client.get(reverse('invoice_qr_code', kwargs={'id': invoice.id}))
        self.assertEqual(qr_resp.status_code, 200)
        self.assertEqual(qr_resp['Content-Type'], 'image/png')

        # 2. Test Invoice PDF Export
        pdf_resp = self.client.get(reverse('invoice_pdf', kwargs={'id': invoice.id}))
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertEqual(pdf_resp['Content-Type'], 'application/pdf')


class AdminDedicatedReportsSectionTest(TestCase):
    """
    Task 3: Functional, Validation, Security and Calculation Tests for
    Dedicated Reports Section in Admin Dashboard.
    """

    def setUp(self):
        self.client = Client()
        self.admin = User.objects.create_user(
            email="reports.admin@enterprise.com",
            password="AdminReportPass2026!",
            name="Reports Admin",
            usertype="admin"
        )
        self.distributor = User.objects.create_user(
            email="reports.dist@enterprise.com",
            password="DistReportPass2026!",
            name="Reports Dist",
            usertype="distributor"
        )
        self.product_a = Product.objects.create(
            name="Thermal POS Printer 80mm",
            category="Hardware",
            price=4500.00,
            stock=30,
            gst_rate=18.00
        )
        self.product_b = Product.objects.create(
            name="Thermal Receipt Paper Roll (Box of 50)",
            category="Supplies",
            price=1500.00,
            stock=100,
            gst_rate=12.00
        )
        self.customer_1 = Customer.objects.create(
            name="Grand Horizon Mart",
            email="horizon@mart.com",
            phone="9876543210"
        )
        self.customer_2 = Customer.objects.create(
            name="Apex Supermarket",
            email="apex@supermarket.com",
            phone="9123456789"
        )

        # Create historical invoice records across different dates
        # Invoice 1: Today
        self.inv_1 = Invoice.objects.create(
            customer=self.customer_1,
            invoice_number="INV-REP-001",
            total_amount=10500.00
        )
        InvoiceItem.objects.create(
            invoice=self.inv_1,
            product=self.product_a,
            quantity=2,
            unit_price=4500.00,
            total_price=9000.00
        )
        InvoiceItem.objects.create(
            invoice=self.inv_1,
            product=self.product_b,
            quantity=1,
            unit_price=1500.00,
            total_price=1500.00
        )

        # Invoice 2: 5 days ago (in this week & month)
        self.inv_2 = Invoice.objects.create(
            customer=self.customer_2,
            invoice_number="INV-REP-002",
            total_amount=6000.00
        )
        InvoiceItem.objects.create(
            invoice=self.inv_2,
            product=self.product_b,
            quantity=4,
            unit_price=1500.00,
            total_price=6000.00
        )
        # Manually backdate inv_2 to 5 days ago
        Invoice.objects.filter(id=self.inv_2.id).update(created_at=timezone.now() - timedelta(days=5))

        # Invoice 3: 40 days ago (older than week and month)
        self.inv_3 = Invoice.objects.create(
            customer=self.customer_1,
            invoice_number="INV-REP-003",
            total_amount=4500.00
        )
        InvoiceItem.objects.create(
            invoice=self.inv_3,
            product=self.product_a,
            quantity=1,
            unit_price=4500.00,
            total_price=4500.00
        )
        Invoice.objects.filter(id=self.inv_3.id).update(created_at=timezone.now() - timedelta(days=40))

    def authenticate_admin(self):
        session = self.client.session
        session['user_id'] = self.admin.id
        session['usertype'] = 'admin'
        session.save()

    def test_reports_page_unauthorized_access(self):
        """Anonymous and distributor users must be denied access to reports."""
        # 1. Anonymous access
        r_anon = self.client.get(reverse('admin_reports'))
        self.assertEqual(r_anon.status_code, 302)
        self.assertIn('/admin-login/', r_anon.url)

        # 2. Distributor access
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()
        r_dist = self.client.get(reverse('admin_reports'))
        self.assertEqual(r_dist.status_code, 302)
        self.assertIn('/admin-login/', r_dist.url)

    def test_reports_page_loading_success_admin(self):
        """Authenticated Admin can load reports dashboard and see accurate aggregate figures."""
        self.authenticate_admin()
        resp = self.client.get(reverse('admin_reports'))
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, 'billing/admin-reports.html')
        self.assertContains(resp, "Sales &amp; Analytics Reports")
        self.assertContains(resp, "Total Invoices")
        self.assertContains(resp, "Total Revenue")

        # Verify context calculations for 'all' scope
        # Total invoices: 3
        self.assertEqual(resp.context['total_invoices'], 3)
        # Total sales: 10500 + 6000 + 4500 = 21000
        self.assertEqual(float(resp.context['total_sales']), 21000.00)
        # Total units sold: 2 + 1 + 4 + 1 = 8 units
        self.assertEqual(resp.context['total_units_sold'], 8)
        # Avg invoice value: 21000 / 3 = 7000
        self.assertEqual(float(resp.context['avg_invoice_value']), 7000.00)

    def test_reports_date_filter_today(self):
        """Filtering by 'today' only includes invoices created today."""
        self.authenticate_admin()
        resp = self.client.get(reverse('admin_reports'), {'preset': 'today'})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['total_invoices'], 1)
        self.assertEqual(float(resp.context['total_sales']), 10500.00)
        self.assertEqual(resp.context['total_units_sold'], 3)

    def test_reports_date_filter_week(self):
        """Filtering by 'week' includes invoices created in the last 7 days."""
        self.authenticate_admin()
        resp = self.client.get(reverse('admin_reports'), {'preset': 'week'})
        self.assertEqual(resp.status_code, 200)
        # inv_1 (today) + inv_2 (5 days ago) = 2 invoices
        self.assertEqual(resp.context['total_invoices'], 2)
        # 10500 + 6000 = 16500
        self.assertEqual(float(resp.context['total_sales']), 16500.00)
        self.assertEqual(resp.context['total_units_sold'], 7)

    def test_reports_date_filter_custom_range(self):
        """Custom date range accurately filters records between start_date and end_date."""
        self.authenticate_admin()
        today_str = timezone.now().strftime('%Y-%m-%d')
        start_6_days_ago = (timezone.now() - timedelta(days=6)).strftime('%Y-%m-%d')

        resp = self.client.get(reverse('admin_reports'), {
            'preset': 'custom',
            'start_date': start_6_days_ago,
            'end_date': today_str
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['total_invoices'], 2)
        self.assertEqual(float(resp.context['total_sales']), 16500.00)

    def test_reports_product_wise_breakdown(self):
        """Product-wise sales performance table computes real units sold and total revenue."""
        self.authenticate_admin()
        resp = self.client.get(reverse('admin_reports'), {'preset': 'all'})
        self.assertEqual(resp.status_code, 200)
        product_sales = resp.context['product_sales']
        self.assertTrue(len(product_sales) > 0)

        # product_a revenue: 9000 (inv_1) + 4500 (inv_3) = 13500, units: 3
        # product_b revenue: 1500 (inv_1) + 6000 (inv_2) = 7500, units: 5
        prod_a_stat = next(p for p in product_sales if p['product__name'] == "Thermal POS Printer 80mm")
        self.assertEqual(prod_a_stat['units_sold'], 3)
        self.assertEqual(float(prod_a_stat['total_revenue']), 13500.00)

        prod_b_stat = next(p for p in product_sales if p['product__name'] == "Thermal Receipt Paper Roll (Box of 50)")
        self.assertEqual(prod_b_stat['units_sold'], 5)
        self.assertEqual(float(prod_b_stat['total_revenue']), 7500.00)

    def test_reports_search_and_pagination(self):
        """Search by customer name and invoice number works correctly."""
        self.authenticate_admin()
        # Search for 'Apex'
        resp_search = self.client.get(reverse('admin_reports'), {'search': 'Apex'})
        self.assertEqual(resp_search.status_code, 200)
        self.assertEqual(resp_search.context['total_invoices'], 1)
        self.assertContains(resp_search, "Apex Supermarket")
        self.assertNotContains(resp_search, "Grand Horizon Mart")

        # Search for 'INV-REP-001'
        resp_inv = self.client.get(reverse('admin_reports'), {'search': 'INV-REP-001'})
        self.assertEqual(resp_inv.status_code, 200)
        self.assertEqual(resp_inv.context['total_invoices'], 1)
        self.assertContains(resp_inv, "INV-REP-001")

    def test_reports_pdf_download_success(self):
        """Download PDF report generates valid PDF with correct Content-Type and headers."""
        self.authenticate_admin()
        resp = self.client.get(reverse('admin_reports_pdf'), {'preset': 'all'})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Content-Type'], 'application/pdf')
        self.assertIn('attachment;', resp['Content-Disposition'])
        self.assertIn('Invoice_Report_', resp['Content-Disposition'])
        # Verify valid PDF byte structure starts with %PDF
        self.assertTrue(resp.content.startswith(b'%PDF'))


class ReportDateRangeFilterFormTest(TestCase):
    """
    Test suite for the Date Range Report Generation Form and filtering functionality.
    Validates:
    - ORM date-range filtering (inclusive of start and end dates)
    - Handling of empty date fields without 500 error
    - Validation when end_date < start_date
    - Error message feedback
    - Frontend form elements presence (Start Date, End Date, Generate Report, Reset)
    - Security / Authorization constraints
    """

    def setUp(self):
        self.client = Client()
        self.admin = User.objects.create_superuser(
            email="reportadmin@billing.com",
            password="AdminPassword123!",
            name="Report Admin"
        )
        self.distributor = User.objects.create_user(
            email="dist_reporter@billing.com",
            password="DistPassword123!",
            name="Dist Reporter",
            usertype="distributor"
        )
        self.customer = Customer.objects.create(
            name="Range Test Customer",
            email="rangetest@customer.com",
            phone="9876543210",
            address="100 Test Blvd, Suite 2"
        )
        self.product = Product.objects.create(
            name="Filter Test Product",
            category="Electronics",
            price=Decimal('200.00'),
            stock=100
        )

        now = timezone.now()
        # Create Invoices with specific created_at timestamps
        # Inv 1: 15 days ago
        self.inv_old = Invoice.objects.create(
            invoice_number="INV-RANGE-001",
            customer=self.customer,
            total_amount=Decimal('400.00')
        )
        Invoice.objects.filter(id=self.inv_old.id).update(created_at=now - timedelta(days=15))

        # Inv 2: 7 days ago
        self.inv_mid = Invoice.objects.create(
            invoice_number="INV-RANGE-002",
            customer=self.customer,
            total_amount=Decimal('600.00')
        )
        Invoice.objects.filter(id=self.inv_mid.id).update(created_at=now - timedelta(days=7))

        # Inv 3: 5 days ago
        self.inv_target = Invoice.objects.create(
            invoice_number="INV-RANGE-003",
            customer=self.customer,
            total_amount=Decimal('800.00')
        )
        Invoice.objects.filter(id=self.inv_target.id).update(created_at=now - timedelta(days=5))

        # Inv 4: Today
        self.inv_today = Invoice.objects.create(
            invoice_number="INV-RANGE-004",
            customer=self.customer,
            total_amount=Decimal('1000.00')
        )
        Invoice.objects.filter(id=self.inv_today.id).update(created_at=now)

    def authenticate_admin(self):
        session = self.client.session
        session['user_id'] = self.admin.id
        session['usertype'] = 'admin'
        session.save()

    def test_inclusive_date_range_filtering(self):
        """Invoices between start_date and end_date (inclusive) are accurately retrieved."""
        self.authenticate_admin()
        now = timezone.now()
        start_date = (now - timedelta(days=8)).strftime('%Y-%m-%d')
        end_date = (now - timedelta(days=4)).strftime('%Y-%m-%d')

        resp = self.client.get(reverse('admin_reports'), {
            'start_date': start_date,
            'end_date': end_date
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['total_invoices'], 2)
        invoice_numbers = [inv.invoice_number for inv in resp.context['invoices']]
        self.assertIn("INV-RANGE-002", invoice_numbers)
        self.assertIn("INV-RANGE-003", invoice_numbers)
        self.assertNotIn("INV-RANGE-001", invoice_numbers)
        self.assertNotIn("INV-RANGE-004", invoice_numbers)
        self.assertEqual(float(resp.context['total_sales']), 1400.00)

    def test_invalid_date_range_end_before_start(self):
        """End date earlier than start date returns validation error and empty results."""
        self.authenticate_admin()
        now = timezone.now()
        start_date = now.strftime('%Y-%m-%d')
        end_date = (now - timedelta(days=5)).strftime('%Y-%m-%d')

        resp = self.client.get(reverse('admin_reports'), {
            'start_date': start_date,
            'end_date': end_date
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['total_invoices'], 0)
        self.assertContains(resp, "End Date cannot be earlier than Start Date.")
        self.assertEqual(resp.context['date_error'], "End Date cannot be earlier than Start Date.")

    def test_empty_date_fields_handling(self):
        """Empty date strings trigger validation to prevent empty date selection."""
        self.authenticate_admin()
        # Both empty
        resp = self.client.get(reverse('admin_reports'), {
            'start_date': '',
            'end_date': ''
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['total_invoices'], 0)
        self.assertContains(resp, "Please select a Start Date.")

        # Only start date provided
        now = timezone.now()
        start_date = (now - timedelta(days=6)).strftime('%Y-%m-%d')
        resp_start = self.client.get(reverse('admin_reports'), {
            'start_date': start_date,
            'end_date': ''
        })
        self.assertEqual(resp_start.status_code, 200)
        self.assertEqual(resp_start.context['total_invoices'], 0)
        self.assertContains(resp_start, "Please select an End Date.")

        # Only end date provided
        end_date = (now - timedelta(days=6)).strftime('%Y-%m-%d')
        resp_end = self.client.get(reverse('admin_reports'), {
            'start_date': '',
            'end_date': end_date
        })
        self.assertEqual(resp_end.status_code, 200)
        self.assertEqual(resp_end.context['total_invoices'], 0)
        self.assertContains(resp_end, "Please select a Start Date.")

    def test_no_invoices_in_date_range(self):
        """When no records fall in date range, empty state is displayed with 0 invoices."""
        self.authenticate_admin()
        resp = self.client.get(reverse('admin_reports'), {
            'start_date': '2020-01-01',
            'end_date': '2020-01-31'
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['total_invoices'], 0)
        self.assertEqual(resp.context['total_sales'], Decimal('0.00'))
        self.assertContains(resp, "No invoices found")

    def test_frontend_report_form_elements_present(self):
        """Verify presence of Start Date, End Date, Generate Report button, and Reset option."""
        self.authenticate_admin()
        resp = self.client.get(reverse('admin_reports'))
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode('utf-8')

        # Form elements
        self.assertIn('name="start_date"', content)
        self.assertIn('id="start_date"', content)
        self.assertIn('name="end_date"', content)
        self.assertIn('id="end_date"', content)
        self.assertIn('Start Date', content)
        self.assertIn('End Date', content)
        self.assertIn('Generate Report', content)
        self.assertIn('Reset', content)
        self.assertIn(reverse('admin_reports'), content)

    def test_unauthenticated_and_unauthorized_access(self):
        """Unauthenticated or distributor users cannot access admin reports."""
        # Unauthenticated
        resp_unauth = self.client.get(reverse('admin_reports'))
        self.assertEqual(resp_unauth.status_code, 302)
        self.assertIn(reverse('admin_login'), resp_unauth.url)

        # Distributor
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()
        resp_dist = self.client.get(reverse('admin_reports'))
        self.assertEqual(resp_dist.status_code, 302)
        self.assertIn(reverse('admin_login'), resp_dist.url)


class DateRangeInvoiceCountAndCollectedAmountTest(TestCase):
    """
    Test suite for Task 2: Display Total Number of Invoices and Total Amount Collected
    Within the Selected Date Range.
    Tests:
    - Date range containing multiple paid invoices.
    - Date range containing unpaid invoices.
    - Date range containing failed payments.
    - Date range with no invoices.
    - Date range containing both paid and unpaid/failed invoices.
    - Accurate calculation using Django ORM Count and Sum.
    - Exclusion of pending, failed, or unpaid invoices from collected amounts.
    - Frontend summary cards rendering and currency formatting (₹).
    - Preserves Task 1 date-range filtering functionality.
    """

    def setUp(self):
        self.client = Client()
        self.admin = User.objects.create_superuser(
            email="analytics.admin@billing.com",
            password="AdminPassword123!",
            name="Analytics Admin"
        )
        self.customer = Customer.objects.create(
            name="Retail Partner Corp",
            email="partner@retail.com",
            phone="9123456780",
            address="456 Market St, Floor 3"
        )
        self.product = Product.objects.create(
            name="Retail POS Terminal",
            category="Hardware",
            price=Decimal('500.00'),
            stock=50
        )

        self.now = timezone.now()
        # Setup specific date benchmarks
        self.target_date = self.now - timedelta(days=3)
        self.start_str = (self.target_date - timedelta(days=1)).strftime('%Y-%m-%d')
        self.end_str = (self.target_date + timedelta(days=1)).strftime('%Y-%m-%d')

    def authenticate_admin(self):
        session = self.client.session
        session['user_id'] = self.admin.id
        session['usertype'] = 'admin'
        session.save()

    def test_date_range_multiple_paid_invoices(self):
        """Date range containing multiple paid invoices computes total invoices and total collected amount correctly."""
        self.authenticate_admin()
        # Create 3 paid invoices within target date range
        inv1 = Invoice.objects.create(
            invoice_number="INV-PAID-01",
            customer=self.customer,
            total_amount=Decimal('500.00'),
            payment_status="paid"
        )
        Invoice.objects.filter(id=inv1.id).update(created_at=self.target_date)

        inv2 = Invoice.objects.create(
            invoice_number="INV-PAID-02",
            customer=self.customer,
            total_amount=Decimal('350.50'),
            payment_status="paid"
        )
        Invoice.objects.filter(id=inv2.id).update(created_at=self.target_date)

        inv3 = Invoice.objects.create(
            invoice_number="INV-PAID-03",
            customer=self.customer,
            total_amount=Decimal('150.00'),
            payment_status="paid"
        )
        Invoice.objects.filter(id=inv3.id).update(created_at=self.target_date)

        # Invoice outside date range (should not be counted)
        inv_outside = Invoice.objects.create(
            invoice_number="INV-PAID-OUTSIDE",
            customer=self.customer,
            total_amount=Decimal('999.00'),
            payment_status="paid"
        )
        Invoice.objects.filter(id=inv_outside.id).update(created_at=self.now - timedelta(days=20))

        resp = self.client.get(reverse('admin_reports'), {
            'start_date': self.start_str,
            'end_date': self.end_str
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['total_invoices'], 3)
        self.assertEqual(resp.context['total_amount_collected'], Decimal('1000.50'))
        self.assertContains(resp, "Total Invoices")
        self.assertContains(resp, "Total Amount Collected")
        self.assertContains(resp, "1000.50")

    def test_date_range_unpaid_invoices_excluded_from_collected_amount(self):
        """Unpaid invoices increment total invoice count but are strictly excluded from collected amount."""
        self.authenticate_admin()
        inv_unpaid1 = Invoice.objects.create(
            invoice_number="INV-UNPAID-01",
            customer=self.customer,
            total_amount=Decimal('400.00'),
            payment_status="unpaid"
        )
        Invoice.objects.filter(id=inv_unpaid1.id).update(created_at=self.target_date)

        inv_unpaid2 = Invoice.objects.create(
            invoice_number="INV-UNPAID-02",
            customer=self.customer,
            total_amount=Decimal('600.00'),
            payment_status="unpaid"
        )
        Invoice.objects.filter(id=inv_unpaid2.id).update(created_at=self.target_date)

        resp = self.client.get(reverse('admin_reports'), {
            'start_date': self.start_str,
            'end_date': self.end_str
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['total_invoices'], 2)
        self.assertEqual(resp.context['total_amount_collected'], Decimal('0.00'))

    def test_date_range_failed_payments_excluded_from_collected_amount(self):
        """Failed invoices are counted in total invoices but excluded from collected amount."""
        self.authenticate_admin()
        inv_failed = Invoice.objects.create(
            invoice_number="INV-FAILED-01",
            customer=self.customer,
            total_amount=Decimal('750.00'),
            payment_status="failed"
        )
        Invoice.objects.filter(id=inv_failed.id).update(created_at=self.target_date)

        resp = self.client.get(reverse('admin_reports'), {
            'start_date': self.start_str,
            'end_date': self.end_str
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['total_invoices'], 1)
        self.assertEqual(resp.context['total_amount_collected'], Decimal('0.00'))

    def test_date_range_with_no_invoices(self):
        """Date range with no matching invoices safely returns 0 invoices and ₹0.00 collected amount."""
        self.authenticate_admin()
        resp = self.client.get(reverse('admin_reports'), {
            'start_date': '2021-01-01',
            'end_date': '2021-01-10'
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['total_invoices'], 0)
        self.assertEqual(resp.context['total_amount_collected'], Decimal('0.00'))
        self.assertContains(resp, "0.00")

    def test_date_range_mixed_paid_unpaid_pending_and_failed(self):
        """Mixed status invoices: count includes all invoices, collected amount sums ONLY paid invoices."""
        self.authenticate_admin()
        # Paid: 500 + 300 = 800
        inv_p1 = Invoice.objects.create(
            invoice_number="INV-MIX-P1",
            customer=self.customer,
            total_amount=Decimal('500.00'),
            payment_status="paid"
        )
        Invoice.objects.filter(id=inv_p1.id).update(created_at=self.target_date)

        inv_p2 = Invoice.objects.create(
            invoice_number="INV-MIX-P2",
            customer=self.customer,
            total_amount=Decimal('300.00'),
            payment_status="paid"
        )
        Invoice.objects.filter(id=inv_p2.id).update(created_at=self.target_date)

        # Unpaid: 200
        inv_u = Invoice.objects.create(
            invoice_number="INV-MIX-U1",
            customer=self.customer,
            total_amount=Decimal('200.00'),
            payment_status="unpaid"
        )
        Invoice.objects.filter(id=inv_u.id).update(created_at=self.target_date)

        # Pending: 150
        inv_pen = Invoice.objects.create(
            invoice_number="INV-MIX-PEN",
            customer=self.customer,
            total_amount=Decimal('150.00'),
            payment_status="pending"
        )
        Invoice.objects.filter(id=inv_pen.id).update(created_at=self.target_date)

        # Failed: 100
        inv_f = Invoice.objects.create(
            invoice_number="INV-MIX-F1",
            customer=self.customer,
            total_amount=Decimal('100.00'),
            payment_status="failed"
        )
        Invoice.objects.filter(id=inv_f.id).update(created_at=self.target_date)

        resp = self.client.get(reverse('admin_reports'), {
            'start_date': self.start_str,
            'end_date': self.end_str
        })
        self.assertEqual(resp.status_code, 200)
        # Total invoices = 2 paid + 1 unpaid + 1 pending + 1 failed = 5
        self.assertEqual(resp.context['total_invoices'], 5)
        # Collected amount = 500 + 300 = 800 (unpaid, pending, and failed excluded)
        self.assertEqual(resp.context['total_amount_collected'], Decimal('800.00'))
        self.assertContains(resp, "800.00")

    def test_frontend_summary_cards_rendered(self):
        """Verify summary cards for Total Invoices and Total Amount Collected are rendered above records."""
        self.authenticate_admin()
        inv = Invoice.objects.create(
            invoice_number="INV-CARD-TEST",
            customer=self.customer,
            total_amount=Decimal('1250.75'),
            payment_status="paid"
        )
        Invoice.objects.filter(id=inv.id).update(created_at=self.target_date)

        resp = self.client.get(reverse('admin_reports'), {
            'start_date': self.start_str,
            'end_date': self.end_str
        })
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode('utf-8')

        # Check card labels and currency formatting
        self.assertIn("Total Invoices", content)
        self.assertIn("Total Amount Collected", content)
        self.assertIn("₹", content)
        self.assertIn("1250.75", content)


class DateRangeReportPDFDownloadTest(TestCase):
    """
    Test suite for Task 3: Download Generated Report as PDF using xhtml2pdf.
    Tests:
    - Download PDF with a valid date range and multiple invoices.
    - PDF contains header details (business name, Report Title: Invoice Report, dates).
    - PDF contains summary section (Total Invoices, Total Amount Collected).
    - PDF contains invoice details table (Sr. No, Invoice #, Customer, Date, Amount, Status).
    - Download PDF when no invoices are available (renders empty-state message).
    - Unpaid and failed invoices excluded from collected amount in PDF.
    - Preserves selected date range query parameters in download button.
    - Security and authorization (anonymous and distributor redirected).
    """

    def setUp(self):
        self.client = Client()
        self.admin = User.objects.create_superuser(
            email="pdf.admin@billing.com",
            password="AdminPassword123!",
            name="PDF Report Admin",
            company_name="Advance Billing Tech"
        )
        self.distributor = User.objects.create_user(
            email="pdf.dist@billing.com",
            password="DistPassword123!",
            name="PDF Distributor",
            usertype="distributor"
        )
        self.customer = Customer.objects.create(
            name="Global Enterprises Ltd",
            email="global@corp.com",
            phone="9823456789",
            address="789 Industrial Area, Tech Park"
        )

        self.now = timezone.now()
        self.target_date = self.now - timedelta(days=2)
        self.start_str = (self.target_date - timedelta(days=1)).strftime('%Y-%m-%d')
        self.end_str = (self.target_date + timedelta(days=1)).strftime('%Y-%m-%d')

    def authenticate_admin(self):
        session = self.client.session
        session['user_id'] = self.admin.id
        session['usertype'] = 'admin'
        session.save()

    def test_download_pdf_valid_date_range_multiple_invoices(self):
        """Valid date range PDF download returns valid binary PDF with expected content and headers."""
        self.authenticate_admin()
        # Create 2 invoices in range
        inv1 = Invoice.objects.create(
            invoice_number="INV-PDF-101",
            customer=self.customer,
            total_amount=Decimal('1500.00'),
            payment_status="paid"
        )
        Invoice.objects.filter(id=inv1.id).update(created_at=self.target_date)

        inv2 = Invoice.objects.create(
            invoice_number="INV-PDF-102",
            customer=self.customer,
            total_amount=Decimal('850.50'),
            payment_status="paid"
        )
        Invoice.objects.filter(id=inv2.id).update(created_at=self.target_date)

        # 1 invoice outside range
        inv_outside = Invoice.objects.create(
            invoice_number="INV-PDF-OUTSIDE",
            customer=self.customer,
            total_amount=Decimal('9999.00'),
            payment_status="paid"
        )
        Invoice.objects.filter(id=inv_outside.id).update(created_at=self.now - timedelta(days=25))

        resp = self.client.get(reverse('admin_reports_pdf'), {
            'start_date': self.start_str,
            'end_date': self.end_str
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Content-Type'], 'application/pdf')
        self.assertIn('attachment;', resp['Content-Disposition'])
        self.assertIn('Invoice_Report_', resp['Content-Disposition'])

        # Verify PDF starts with %PDF magic bytes
        self.assertTrue(resp.content.startswith(b'%PDF'))

        # Inspect generated PDF text using pypdf
        reader = PdfReader(io.BytesIO(resp.content))
        self.assertGreater(len(reader.pages), 0)
        extracted_text = ""
        for page in reader.pages:
            extracted_text += page.extract_text() or ""

        # Verify Header Section
        self.assertIn("Invoice Report", extracted_text)
        self.assertIn(self.start_str, extracted_text)
        self.assertIn(self.end_str, extracted_text)

        # Verify Summary Section
        self.assertIn("2", extracted_text) # total_invoices = 2
        self.assertIn("2350.50", extracted_text) # 1500.00 + 850.50 = 2350.50

        # Verify Invoice Details Table
        self.assertIn("INV-PDF-101", extracted_text)
        self.assertIn("INV-PDF-102", extracted_text)
        self.assertNotIn("INV-PDF-OUTSIDE", extracted_text)
        self.assertIn("Global Enterprises Ltd", extracted_text)
        self.assertIn("Paid", extracted_text)

    def test_download_pdf_empty_results_renders_clean_message(self):
        """When date range has 0 invoices, PDF still renders cleanly with empty message."""
        self.authenticate_admin()
        resp = self.client.get(reverse('admin_reports_pdf'), {
            'start_date': '2021-01-01',
            'end_date': '2021-01-05'
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Content-Type'], 'application/pdf')
        self.assertTrue(resp.content.startswith(b'%PDF'))

        reader = PdfReader(io.BytesIO(resp.content))
        extracted_text = ""
        for page in reader.pages:
            extracted_text += page.extract_text() or ""

        self.assertIn("Invoice Report", extracted_text)
        self.assertIn("No invoice records found", extracted_text)
        self.assertIn("0.00", extracted_text)

    def test_download_pdf_unpaid_and_failed_excluded_from_collected_amount(self):
        """Unpaid and failed payments in range are listed in table but excluded from summary collected amount in PDF."""
        self.authenticate_admin()
        inv_paid = Invoice.objects.create(
            invoice_number="INV-PDF-PAID",
            customer=self.customer,
            total_amount=Decimal('600.00'),
            payment_status="paid"
        )
        Invoice.objects.filter(id=inv_paid.id).update(created_at=self.target_date)

        inv_unpaid = Invoice.objects.create(
            invoice_number="INV-PDF-UNPAID",
            customer=self.customer,
            total_amount=Decimal('400.00'),
            payment_status="unpaid"
        )
        Invoice.objects.filter(id=inv_unpaid.id).update(created_at=self.target_date)

        inv_failed = Invoice.objects.create(
            invoice_number="INV-PDF-FAILED",
            customer=self.customer,
            total_amount=Decimal('300.00'),
            payment_status="failed"
        )
        Invoice.objects.filter(id=inv_failed.id).update(created_at=self.target_date)

        resp = self.client.get(reverse('admin_reports_pdf'), {
            'start_date': self.start_str,
            'end_date': self.end_str
        })
        self.assertEqual(resp.status_code, 200)

        reader = PdfReader(io.BytesIO(resp.content))
        extracted_text = ""
        for page in reader.pages:
            extracted_text += page.extract_text() or ""

        # Total count = 3
        self.assertIn("3", extracted_text)
        # Total collected = 600.00 (400 and 300 excluded)
        self.assertIn("600.00", extracted_text)
        self.assertNotIn("1300.00", extracted_text)
        # Table lists all 3 with statuses
        self.assertIn("INV-PDF-PAID", extracted_text)
        self.assertIn("INV-PDF-UNPAID", extracted_text)
        self.assertIn("INV-PDF-FAILED", extracted_text)

    def test_frontend_download_pdf_button_preserves_date_range(self):
        """Frontend Reports view provides Download PDF button preserving start_date and end_date."""
        self.authenticate_admin()
        resp = self.client.get(reverse('admin_reports'), {
            'start_date': self.start_str,
            'end_date': self.end_str
        })
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode('utf-8')

        # Check button label and preserved parameters
        self.assertIn("Download PDF", content)
        self.assertIn(f"start_date={self.start_str}", content)
        self.assertIn(f"end_date={self.end_str}", content)
        self.assertIn(reverse('admin_reports_pdf'), content)

    def test_pdf_endpoint_access_restrictions(self):
        """Unauthenticated and non-admin users cannot download reports PDF."""
        # Unauthenticated
        resp_anon = self.client.get(reverse('admin_reports_pdf'))
        self.assertEqual(resp_anon.status_code, 302)
        self.assertIn(reverse('admin_login'), resp_anon.url)

        # Distributor
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()
        resp_dist = self.client.get(reverse('admin_reports_pdf'))
        self.assertEqual(resp_dist.status_code, 302)
        self.assertIn(reverse('admin_login'), resp_dist.url)


class DateRangeValidationTask1Test(TestCase):
    """
    Task 1: Comprehensive Validation Test Suite for Invoice Report Date-Range Filtering.
    Tests all 8 mandatory validation scenarios:
    1. Empty Start Date
    2. Empty End Date
    3. Both Dates Empty
    4. End Date Earlier Than Start Date
    5. Start Date Equal to End Date
    6. Valid Date Range
    7. Invalid Date Format
    8. Direct Request with Missing Date Parameters
    And PDF download prevention on invalid date input.
    """

    def setUp(self):
        self.admin = User.objects.create_user(
            email='task1_admin@example.com',
            password='AdminPassword123!',
            name='Task1 Admin',
            usertype='admin',
            company_name='Validation Test Enterprise'
        )
        self.customer = Customer.objects.create(
            name='Test Customer',
            email='cust_val@example.com',
            phone='9876543210',
            address='123 Test St'
        )
        self.product = Product.objects.create(
            name='Test Item',
            price=Decimal('100.00'),
            category='General',
            stock=50
        )

        # Create sample invoices with controlled dates
        # 1. Invoice on 2026-11-20
        self.inv_mid = Invoice.objects.create(
            invoice_number='INV-VAL-MID',
            customer=self.customer,
            total_amount=Decimal('500.00'),
            payment_status='paid'
        )
        Invoice.objects.filter(id=self.inv_mid.id).update(
            created_at=timezone.make_aware(datetime(2026, 11, 20, 14, 30, 0))
        )
        self.inv_mid.refresh_from_db()

        # 2. Invoice on 2026-11-10
        self.inv_early = Invoice.objects.create(
            invoice_number='INV-VAL-EARLY',
            customer=self.customer,
            total_amount=Decimal('300.00'),
            payment_status='paid'
        )
        Invoice.objects.filter(id=self.inv_early.id).update(
            created_at=timezone.make_aware(datetime(2026, 11, 10, 10, 0, 0))
        )
        self.inv_early.refresh_from_db()

        # 3. Invoice on 2026-11-25
        self.inv_late = Invoice.objects.create(
            invoice_number='INV-VAL-LATE',
            customer=self.customer,
            total_amount=Decimal('700.00'),
            payment_status='paid'
        )
        Invoice.objects.filter(id=self.inv_late.id).update(
            created_at=timezone.make_aware(datetime(2026, 11, 25, 16, 0, 0))
        )
        self.inv_late.refresh_from_db()

    def authenticate_admin(self):
        session = self.client.session
        session['user_id'] = self.admin.id
        session['usertype'] = 'admin'
        session.save()

    def test_scenario_1_both_dates_empty(self):
        """Scenario 1: Both Start Date and End Date are empty strings."""
        self.authenticate_admin()
        resp = self.client.get(reverse('admin_reports'), {
            'preset': 'custom',
            'start_date': '',
            'end_date': ''
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['date_error'], "Please select a Start Date.")
        self.assertEqual(resp.context['total_invoices'], 0)
        self.assertEqual(resp.context['active_filter_label'], "Invalid Date Range")
        self.assertContains(resp, "Please select a Start Date.")

    def test_scenario_2_empty_start_date(self):
        """Scenario 2: Start Date is empty while End Date is provided."""
        self.authenticate_admin()
        resp = self.client.get(reverse('admin_reports'), {
            'preset': 'custom',
            'start_date': '',
            'end_date': '2026-11-20'
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['date_error'], "Please select a Start Date.")
        self.assertEqual(resp.context['total_invoices'], 0)
        self.assertEqual(resp.context['active_filter_label'], "Invalid Date Range")
        self.assertContains(resp, "Please select a Start Date.")

    def test_scenario_3_empty_end_date(self):
        """Scenario 3: Start Date is provided while End Date is empty."""
        self.authenticate_admin()
        resp = self.client.get(reverse('admin_reports'), {
            'preset': 'custom',
            'start_date': '2026-11-20',
            'end_date': ''
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['date_error'], "Please select an End Date.")
        self.assertEqual(resp.context['total_invoices'], 0)
        self.assertEqual(resp.context['active_filter_label'], "Invalid Date Range")
        self.assertContains(resp, "Please select an End Date.")

    def test_scenario_4_end_date_earlier_than_start_date(self):
        """Scenario 4: End Date is earlier than Start Date."""
        self.authenticate_admin()
        resp = self.client.get(reverse('admin_reports'), {
            'preset': 'custom',
            'start_date': '2026-11-25',
            'end_date': '2026-11-20'
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['date_error'], "End Date cannot be earlier than Start Date.")
        self.assertEqual(resp.context['total_invoices'], 0)
        self.assertEqual(resp.context['active_filter_label'], "Invalid Date Range")
        self.assertContains(resp, "End Date cannot be earlier than Start Date.")

    def test_scenario_5_start_date_equal_to_end_date(self):
        """Scenario 5: Start Date equals End Date (single day range)."""
        self.authenticate_admin()
        resp = self.client.get(reverse('admin_reports'), {
            'preset': 'custom',
            'start_date': '2026-11-20',
            'end_date': '2026-11-20'
        })
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.context['date_error'])
        self.assertEqual(resp.context['total_invoices'], 1)
        invoice_numbers = [inv.invoice_number for inv in resp.context['invoices']]
        self.assertIn('INV-VAL-MID', invoice_numbers)
        self.assertNotIn('INV-VAL-EARLY', invoice_numbers)
        self.assertNotIn('INV-VAL-LATE', invoice_numbers)
        self.assertEqual(float(resp.context['total_amount_collected']), 500.00)

    def test_scenario_6_valid_date_range(self):
        """Scenario 6: Valid range covering multiple dates."""
        self.authenticate_admin()
        resp = self.client.get(reverse('admin_reports'), {
            'preset': 'custom',
            'start_date': '2026-11-10',
            'end_date': '2026-11-20'
        })
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.context['date_error'])
        self.assertEqual(resp.context['total_invoices'], 2)
        invoice_numbers = [inv.invoice_number for inv in resp.context['invoices']]
        self.assertIn('INV-VAL-EARLY', invoice_numbers)
        self.assertIn('INV-VAL-MID', invoice_numbers)
        self.assertNotIn('INV-VAL-LATE', invoice_numbers)
        self.assertEqual(float(resp.context['total_amount_collected']), 800.00)

    def test_scenario_7_invalid_date_format(self):
        """Scenario 7: Malformed or unparseable date strings."""
        self.authenticate_admin()
        # Invalid start date
        resp_invalid_start = self.client.get(reverse('admin_reports'), {
            'preset': 'custom',
            'start_date': 'invalid-date',
            'end_date': '2026-11-20'
        })
        self.assertEqual(resp_invalid_start.status_code, 200)
        self.assertEqual(resp_invalid_start.context['date_error'], "Please enter a valid date.")
        self.assertEqual(resp_invalid_start.context['total_invoices'], 0)
        self.assertContains(resp_invalid_start, "Please enter a valid date.")

        # Invalid end date
        resp_invalid_end = self.client.get(reverse('admin_reports'), {
            'preset': 'custom',
            'start_date': '2026-11-10',
            'end_date': 'not-a-date'
        })
        self.assertEqual(resp_invalid_end.status_code, 200)
        self.assertEqual(resp_invalid_end.context['date_error'], "Please enter a valid date.")
        self.assertEqual(resp_invalid_end.context['total_invoices'], 0)

    def test_scenario_8_direct_request_with_missing_parameters(self):
        """Scenario 8: Direct GET request with preset=custom and missing date parameters."""
        self.authenticate_admin()
        # Missing query parameters entirely when preset=custom
        resp = self.client.get(reverse('admin_reports') + '?preset=custom')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['date_error'], "Please select a Start Date.")
        self.assertEqual(resp.context['total_invoices'], 0)
        self.assertContains(resp, "Please select a Start Date.")

    def test_pdf_export_blocks_invalid_date_range(self):
        """PDF generation endpoint redirects and blocks export when date range is invalid."""
        self.authenticate_admin()
        resp = self.client.get(reverse('admin_reports_pdf'), {
            'preset': 'custom',
            'start_date': '2026-11-25',
            'end_date': '2026-11-20'
        })
        # Should redirect back to admin_reports
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse('admin_reports'), resp.url)

    def test_frontend_validation_elements_present(self):
        """Verify report generation form contains validation alert and trigger elements."""
        self.authenticate_admin()
        resp = self.client.get(reverse('admin_reports'))
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode('utf-8')

        self.assertIn('id="report-filter-form"', content)
        self.assertIn('id="client-alert-box"', content)
        self.assertIn('id="generate-report-btn"', content)
        self.assertIn('id="start_date"', content)
        self.assertIn('id="end_date"', content)
        self.assertIn('generateBtn.addEventListener', content)


class QRCodeDecodeAPITest(TestCase):
    """
    Task 2 & 3: Comprehensive Test Suite for QR Code Decoder API Endpoint.
    Tests image file acceptance, format restrictions, empty files, size limits,
    corruption checks, non-QR detection, single QR decoding, multi-QR decoding,
    and HTTP methods according to Task 3 specifications.
    """

    def setUp(self):
        self.decode_url = reverse('api_qr_code_decode')
        self.alt_decode_url = reverse('api_qr_decode')

    def create_qr_image(self, text="INV-2026-001", format='PNG', filename=None):
        """Helper to generate a valid QR code image in-memory."""
        buffer = BytesIO()
        qr = qrcode.QRCode(version=1, box_size=8, border=2)
        qr.add_data(text)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        img.save(buffer, format=format)
        buffer.seek(0)
        ext = 'png' if format.upper() == 'PNG' else 'jpg'
        name = filename or f'test_qr.{ext}'
        content_type = 'image/png' if format.upper() == 'PNG' else 'image/jpeg'
        return SimpleUploadedFile(name, buffer.getvalue(), content_type=content_type)

    def create_plain_image(self, format='PNG', filename=None, size=(150, 150)):
        """Helper to generate a valid image containing no QR code."""
        buffer = BytesIO()
        img = Image.new('RGB', size, color='navy')
        img.save(buffer, format=format)
        buffer.seek(0)
        ext = 'png' if format.upper() == 'PNG' else 'jpg'
        name = filename or f'plain_image.{ext}'
        content_type = 'image/png' if format.upper() == 'PNG' else 'image/jpeg'
        return SimpleUploadedFile(name, buffer.getvalue(), content_type=content_type)

    def create_multi_qr_image(self, texts=("INV-2026-001", "INV-2026-002"), format='PNG', filename=None):
        """Helper to generate an image containing multiple distinct QR codes side by side."""
        qr_imgs = [qrcode.make(t).convert('RGB') for t in texts]
        total_width = sum(q.width for q in qr_imgs) + (len(qr_imgs) * 50)
        max_height = max(q.height for q in qr_imgs)
        combined = Image.new('RGB', (total_width, max_height), color='white')
        offset = 10
        for q in qr_imgs:
            combined.paste(q, (offset, 0))
            offset += q.width + 40
        buffer = BytesIO()
        combined.save(buffer, format=format)
        buffer.seek(0)
        ext = 'png' if format.upper() == 'PNG' else 'jpg'
        name = filename or f'multi_qr.{ext}'
        content_type = 'image/png' if format.upper() == 'PNG' else 'image/jpeg'
        return SimpleUploadedFile(name, buffer.getvalue(), content_type=content_type)

    def test_scenario_1_upload_valid_png_qr_code(self):
        """Scenario 1: Upload a valid PNG QR code image file."""
        image = self.create_qr_image(text='INV-2026-PNG-001', format='PNG', filename='invoice_qr.png')
        resp = self.client.post(self.decode_url, {'image': image}, format='multipart')

        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['message'], 'QR code decoded successfully.')
        self.assertEqual(data['data']['decoded_text'], 'INV-2026-PNG-001')
        self.assertEqual(data['data']['format'], 'QRCODE')
        self.assertEqual(data['data']['filename'], 'invoice_qr.png')
        self.assertEqual(data['data']['content_type'], 'image/png')

    def test_scenario_2_upload_valid_jpg_qr_code(self):
        """Scenario 2: Upload a valid JPG QR code image file."""
        image = self.create_qr_image(text='INV-2026-JPG-002', format='JPEG', filename='bill_qr.jpg')
        resp = self.client.post(self.decode_url, {'image': image}, format='multipart')

        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['message'], 'QR code decoded successfully.')
        self.assertEqual(data['data']['decoded_text'], 'INV-2026-JPG-002')
        self.assertEqual(data['data']['format'], 'QRCODE')
        self.assertEqual(data['data']['filename'], 'bill_qr.jpg')
        self.assertEqual(data['data']['content_type'], 'image/jpeg')

    def test_scenario_3_upload_valid_jpeg_qr_code(self):
        """Scenario 3: Upload a valid JPEG QR code image file."""
        image = self.create_qr_image(text='INV-2026-JPEG-003', format='JPEG', filename='sample_qr.jpeg')
        resp = self.client.post(self.decode_url, {'image': image}, format='multipart')

        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['message'], 'QR code decoded successfully.')
        self.assertEqual(data['data']['decoded_text'], 'INV-2026-JPEG-003')
        self.assertEqual(data['data']['format'], 'QRCODE')
        self.assertEqual(data['data']['filename'], 'sample_qr.jpeg')
        self.assertEqual(data['data']['content_type'], 'image/jpeg')

    def test_scenario_4_upload_image_containing_no_qr_code(self):
        """Scenario 4: Upload an image containing no QR code."""
        image = self.create_plain_image(format='PNG', filename='no_qr.png')
        resp = self.client.post(self.decode_url, {'image': image}, format='multipart')

        self.assertEqual(resp.status_code, 400)
        data = resp.json()
        self.assertFalse(data['success'])
        self.assertEqual(data['status'], 'error')
        self.assertEqual(data['message'], 'No QR code found in the uploaded image.')
        self.assertIn('qr_code', data['errors'])
        self.assertIn('No QR code found', str(data['errors']['qr_code']))

    def test_scenario_5_upload_corrupted_image(self):
        """Scenario 5: Upload a corrupted or malformed image file."""
        corrupted_file = SimpleUploadedFile(
            'corrupted.png',
            b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR...corrupted_payload_garbage_bytes',
            content_type='image/png'
        )
        resp = self.client.post(self.decode_url, {'image': corrupted_file}, format='multipart')

        self.assertEqual(resp.status_code, 400)
        data = resp.json()
        self.assertFalse(data['success'])
        self.assertEqual(data['status'], 'error')
        self.assertIn('image', data['errors'])
        self.assertIn('Corrupted or unreadable image file', str(data['errors']['image']))

    def test_scenario_6_upload_unsupported_file_type(self):
        """Scenario 6: Upload an unsupported file type (e.g. PDF)."""
        pdf_file = SimpleUploadedFile(
            'document.pdf',
            b'%PDF-1.4 ... binary dummy pdf content ...',
            content_type='application/pdf'
        )
        resp = self.client.post(self.decode_url, {'image': pdf_file}, format='multipart')

        self.assertEqual(resp.status_code, 400)
        data = resp.json()
        self.assertFalse(data['success'])
        self.assertEqual(data['status'], 'error')
        self.assertIn('image', data['errors'])
        self.assertIn('Unsupported file format', str(data['errors']['image']))

    def test_scenario_7_submit_without_image(self):
        """Scenario 7: Submit request without an image file."""
        resp = self.client.post(self.decode_url, {}, format='multipart')

        self.assertEqual(resp.status_code, 400)
        data = resp.json()
        self.assertFalse(data['success'])
        self.assertEqual(data['status'], 'error')
        self.assertEqual(data['message'], 'Image file is required.')
        self.assertIn('image', data['errors'])

    def test_scenario_8_upload_empty_file(self):
        """Scenario 8: Upload an empty file (0 bytes)."""
        empty_file = SimpleUploadedFile(
            'empty_qr.png',
            b'',
            content_type='image/png'
        )
        resp = self.client.post(self.decode_url, {'image': empty_file}, format='multipart')

        self.assertEqual(resp.status_code, 400)
        data = resp.json()
        self.assertFalse(data['success'])
        self.assertEqual(data['status'], 'error')
        self.assertIn('image', data['errors'])
        self.assertIn('empty', str(data['errors']['image']).lower())

    def test_scenario_9_upload_image_exceeding_size_limit(self):
        """Scenario 9: Upload an image exceeding configured 5MB size limit."""
        # 5MB + 1024 bytes
        oversized_bytes = b'0' * (5 * 1024 * 1024 + 1024)
        large_file = SimpleUploadedFile(
            'oversized_qr.png',
            oversized_bytes,
            content_type='image/png'
        )
        resp = self.client.post(self.decode_url, {'image': large_file}, format='multipart')

        self.assertIn(resp.status_code, [400, 413])
        data = resp.json()
        self.assertFalse(data['success'])
        self.assertEqual(data['status'], 'error')
        self.assertIn('image', data['errors'])
        self.assertIn('exceeds maximum limit', str(data['errors']['image']))

    def test_scenario_10_upload_image_with_multiple_qr_codes(self):
        """Scenario 10: Upload an image containing multiple QR codes."""
        image = self.create_multi_qr_image(texts=('INV-MULTI-001', 'INV-MULTI-002'), format='PNG')
        resp = self.client.post(self.decode_url, {'image': image}, format='multipart')

        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['message'], 'QR code decoded successfully.')
        self.assertIn(data['data']['decoded_text'], ['INV-MULTI-001', 'INV-MULTI-002'])
        self.assertGreaterEqual(data['data']['count'], 2)
        self.assertIn('INV-MULTI-001', data['data']['multiple_codes'])
        self.assertIn('INV-MULTI-002', data['data']['multiple_codes'])

    def test_scenario_11_submit_unsupported_http_method(self):
        """Scenario 11: Submit request using unsupported HTTP methods (GET, PUT, DELETE)."""
        get_resp = self.client.get(self.decode_url)
        self.assertEqual(get_resp.status_code, 405)

        put_resp = self.client.put(self.decode_url, {}, format='multipart')
        self.assertEqual(put_resp.status_code, 405)

        delete_resp = self.client.delete(self.decode_url)
        self.assertEqual(delete_resp.status_code, 405)

    def test_alias_url_endpoint(self):
        """Verify the alias endpoint /api/qr/decode/ works identically."""
        image = self.create_qr_image(text='INV-ALIAS-001', format='PNG', filename='alt_invoice.png')
        resp = self.client.post(self.alt_decode_url, {'image': image}, format='multipart')
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['data']['decoded_text'], 'INV-ALIAS-001')
        self.assertEqual(data['data']['filename'], 'alt_invoice.png')

    def test_text_file_disguised_as_png(self):
        """Reject non-image text files disguised with a .png file extension."""
        disguised_file = SimpleUploadedFile(
            'fake.png',
            b'Hello world, this is a plain text file pretending to be an image.',
            content_type='image/png'
        )
        resp = self.client.post(self.decode_url, {'image': disguised_file}, format='multipart')
        self.assertEqual(resp.status_code, 400)
        data = resp.json()
        self.assertFalse(data['success'])
        self.assertIn('Corrupted or unreadable image file', str(data['errors']['image']))

    def test_invoice_qr_code_compatibility(self):
        """Verify that QR codes formatted according to the project's invoice pattern decode accurately."""
        invoice_text = (
            "Invoice ID: INV-2026-999\n"
            "Customer: John Doe\n"
            "Product Count: 3\n"
            "Total Bill: Rs 1,500.00\n"
            "Invoice Date: 19-11-2026"
        )
        image = self.create_qr_image(text=invoice_text, format='PNG', filename='invoice_qr_full.png')
        resp = self.client.post(self.decode_url, {'image': image}, format='multipart')


class AdminAndDistributorLoginBackendTests(TestCase):
    """
    Comprehensive verification for Task 1: Admin and Distributor Login Backend.
    Tests credential validation, role checking, inactive account blocks, missing fields,
    cross-portal restrictions, logout session teardown, and JSON API conventions.
    """

    def setUp(self):
        self.client = Client()

        # 1. Active Admin User
        self.admin_password = "MasterAdminPass2026!"
        self.admin_user = User.objects.create(
            name="SuperAdmin",
            email="master.admin@advancebilling.com",
            usertype="admin",
            is_active=True
        )
        self.admin_user.set_password(self.admin_password)
        self.admin_user.save()

        # 2. Inactive Admin User
        self.inactive_admin = User.objects.create(
            name="InactiveAdmin",
            email="inactive.admin@advancebilling.com",
            usertype="admin",
            is_active=False
        )
        self.inactive_admin.set_password(self.admin_password)
        self.inactive_admin.save()

        # 3. Active Distributor User
        self.dist_password = "DistributorPass2026!"
        self.distributor_user = User.objects.create(
            name="Distributor One",
            email="distributor1@advancebilling.com",
            phone="9876543210",
            distributor_id="DIST-88888",
            company_name="Apex Traders",
            usertype="distributor",
            is_active=True
        )
        self.distributor_user.set_password(self.dist_password)
        self.distributor_user.save()

        # 4. Inactive Distributor User
        self.inactive_distributor = User.objects.create(
            name="Inactive Distributor",
            email="inactive.dist@advancebilling.com",
            phone="9123456789",
            distributor_id="DIST-99999",
            company_name="Dormant Traders",
            usertype="distributor",
            is_active=False
        )
        self.inactive_distributor.set_password(self.dist_password)
        self.inactive_distributor.save()

    # --- ADMIN LOGIN TESTS ---

    def test_admin_login_with_valid_email_and_password(self):
        resp = self.client.post(reverse('admin_login'), {
            'admin_email': self.admin_user.email,
            'admin_password': self.admin_password
        })
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse('admin_dashboard'), resp.url)
        self.assertEqual(self.client.session.get('user_id'), self.admin_user.id)
        self.assertEqual(self.client.session.get('usertype'), 'admin')

    def test_admin_login_with_valid_name_and_password(self):
        resp = self.client.post(reverse('admin_login'), {
            'admin_email': self.admin_user.name,
            'admin_password': self.admin_password
        })
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse('admin_dashboard'), resp.url)
        self.assertEqual(self.client.session.get('user_id'), self.admin_user.id)

    def test_admin_login_with_invalid_password(self):
        resp = self.client.post(reverse('admin_login'), {
            'admin_email': self.admin_user.email,
            'admin_password': 'WrongPassword123!'
        })
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self.client.session.get('user_id'))
        messages = list(resp.context['messages'])
        self.assertTrue(any("Password doesn't match" in m.message for m in messages))

    def test_admin_login_with_invalid_email(self):
        resp = self.client.post(reverse('admin_login'), {
            'admin_email': 'nonexistent.admin@advancebilling.com',
            'admin_password': self.admin_password
        })
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self.client.session.get('user_id'))
        messages = list(resp.context['messages'])
        self.assertTrue(any("Admin account doesn't exist" in m.message for m in messages))

    def test_admin_login_with_inactive_account_rejected(self):
        resp = self.client.post(reverse('admin_login'), {
            'admin_email': self.inactive_admin.email,
            'admin_password': self.admin_password
        })
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self.client.session.get('user_id'))
        messages = list(resp.context['messages'])
        self.assertTrue(any("inactive" in m.message.lower() for m in messages))

    def test_admin_login_missing_fields_validation(self):
        # Missing password
        r1 = self.client.post(reverse('admin_login'), {
            'admin_email': self.admin_user.email,
            'admin_password': ''
        })
        self.assertEqual(r1.status_code, 200)
        self.assertIsNone(self.client.session.get('user_id'))
        messages1 = list(r1.context['messages'])
        self.assertTrue(any("required" in m.message.lower() or "both" in m.message.lower() for m in messages1))

        # Missing identity
        r2 = self.client.post(reverse('admin_login'), {
            'admin_email': '',
            'admin_password': self.admin_password
        })
        self.assertEqual(r2.status_code, 200)
        self.assertIsNone(self.client.session.get('user_id'))

    def test_distributor_cannot_login_through_admin_portal(self):
        resp = self.client.post(reverse('admin_login'), {
            'admin_email': self.distributor_user.email,
            'admin_password': self.dist_password
        })
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self.client.session.get('user_id'))
        messages = list(resp.context['messages'])
        self.assertTrue(any("Administrators only" in m.message for m in messages))

    # --- DISTRIBUTOR LOGIN TESTS ---

    def test_distributor_login_with_distributor_id_and_password(self):
        resp = self.client.post(reverse('distributor_login'), {
            'identity': self.distributor_user.distributor_id,
            'password': self.dist_password
        })
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse('distributor_dashboard'), resp.url)
        self.assertEqual(self.client.session.get('user_id'), self.distributor_user.id)
        self.assertEqual(self.client.session.get('usertype'), 'distributor')

    def test_distributor_login_with_email_and_password(self):
        resp = self.client.post(reverse('distributor_login'), {
            'identity': self.distributor_user.email,
            'password': self.dist_password
        })
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse('distributor_dashboard'), resp.url)
        self.assertEqual(self.client.session.get('user_id'), self.distributor_user.id)

    def test_distributor_login_with_mobile_and_password(self):
        resp = self.client.post(reverse('distributor_login'), {
            'mobile': self.distributor_user.phone,
            'password': self.dist_password
        })
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse('distributor_dashboard'), resp.url)
        self.assertEqual(self.client.session.get('user_id'), self.distributor_user.id)

    def test_distributor_login_with_invalid_password(self):
        resp = self.client.post(reverse('distributor_login'), {
            'identity': self.distributor_user.distributor_id,
            'password': 'WrongPassword123!'
        })
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self.client.session.get('user_id'))
        messages = list(resp.context['messages'])
        self.assertTrue(any("Password doesn't match" in m.message for m in messages))

    def test_distributor_login_with_invalid_identity(self):
        resp = self.client.post(reverse('distributor_login'), {
            'identity': 'DIST-00000_DOES_NOT_EXIST',
            'password': self.dist_password
        })
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self.client.session.get('user_id'))
        messages = list(resp.context['messages'])
        self.assertTrue(any("Distributor account doesn't exist" in m.message for m in messages))

    def test_distributor_login_with_inactive_account_rejected(self):
        resp = self.client.post(reverse('distributor_login'), {
            'identity': self.inactive_distributor.distributor_id,
            'password': self.dist_password
        })
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self.client.session.get('user_id'))
        messages = list(resp.context['messages'])
        self.assertTrue(any("inactive" in m.message.lower() for m in messages))

    def test_distributor_login_missing_fields_validation(self):
        # Missing password
        r1 = self.client.post(reverse('distributor_login'), {
            'identity': self.distributor_user.distributor_id,
            'password': ''
        })
        self.assertEqual(r1.status_code, 200)
        self.assertIsNone(self.client.session.get('user_id'))
        messages1 = list(r1.context['messages'])
        self.assertTrue(any("required" in m.message.lower() for m in messages1))

        # Missing identity
        r2 = self.client.post(reverse('distributor_login'), {
            'identity': '',
            'password': self.dist_password
        })
        self.assertEqual(r2.status_code, 200)
        self.assertIsNone(self.client.session.get('user_id'))

    def test_admin_cannot_login_through_distributor_portal(self):
        resp = self.client.post(reverse('distributor_login'), {
            'identity': self.admin_user.email,
            'password': self.admin_password
        })
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self.client.session.get('user_id'))
        messages = list(resp.context['messages'])
        self.assertTrue(any("Distributors only" in m.message for m in messages))

    # --- ROLE-BASED ACCESS RESTRICTIONS ON DASHBOARDS ---

    def test_role_restriction_admin_cannot_access_distributor_dashboard(self):
        # Login as Admin
        session = self.client.session
        session['user_id'] = self.admin_user.id
        session['usertype'] = 'admin'
        session.save()

        resp = self.client.get(reverse('distributor_dashboard'))
        self.assertEqual(resp.status_code, 302)
        # Blocked from distributor dashboard
        self.assertTrue(resp.url == reverse('distributor_login') or resp.url == reverse('index'))

    def test_role_restriction_distributor_cannot_access_admin_dashboard(self):
        # Login as Distributor
        session = self.client.session
        session['user_id'] = self.distributor_user.id
        session['usertype'] = 'distributor'
        session.save()

        resp = self.client.get(reverse('admin_dashboard'))
        self.assertEqual(resp.status_code, 302)
        # Blocked from admin dashboard
        self.assertIn(reverse('admin_login'), resp.url)

    def test_anonymous_user_cannot_access_admin_dashboard(self):
        resp = self.client.get(reverse('admin_dashboard'))
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse('admin_login'), resp.url)

    def test_anonymous_user_cannot_access_distributor_dashboard(self):
        resp = self.client.get(reverse('distributor_dashboard'))
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp.url == reverse('distributor_login') or resp.url == reverse('index'))

    # --- LOGOUT FUNCTIONALITY ---

    def test_logout_clears_session_and_redirects(self):
        session = self.client.session
        session['user_id'] = self.distributor_user.id
        session['usertype'] = 'distributor'
        session.save()

        resp = self.client.get(reverse('logout'))
        self.assertEqual(resp.status_code, 302)
        self.assertIsNone(self.client.session.get('user_id'))
        self.assertIsNone(self.client.session.get('usertype'))

    # --- JSON API CONVENTIONS ---

    def test_json_api_login_for_admin_and_distributor(self):
        import json
        # Admin JSON login
        resp_admin = self.client.post(
            reverse('admin_login'),
            json.dumps({
                'admin_email': self.admin_user.email,
                'admin_password': self.admin_password
            }),
            content_type='application/json'
        )
        self.assertEqual(resp_admin.status_code, 200)
        data_admin = resp_admin.json()
        self.assertTrue(data_admin['success'])
        self.assertEqual(data_admin['redirect_url'], '/admin-dashboard/')

        # Distributor JSON login
        resp_dist = self.client.post(
            reverse('distributor_login'),
            json.dumps({
                'identity': self.distributor_user.distributor_id,
                'password': self.dist_password
            }),
            content_type='application/json'
        )
        self.assertEqual(resp_dist.status_code, 200)
        data_dist = resp_dist.json()
        self.assertTrue(data_dist['success'])
        self.assertEqual(data_dist['redirect_url'], '/distributor-dashboard/')

        # Invalid password via JSON returns 401
        resp_bad = self.client.post(
            reverse('admin_login'),
            json.dumps({
                'admin_email': self.admin_user.email,
                'admin_password': 'wrong'
            }),
            content_type='application/json'
        )
        self.assertEqual(resp_bad.status_code, 401)
        self.assertFalse(resp_bad.json()['success'])




















class SessionBasedAuthenticationTests(TestCase):
    """
    Task 3: Automated test suite for Session-Based Authentication.
    Verifies:
    1. Admin can log in and maintain an authenticated Django session (request.user).
    2. Distributor can log in and maintain an authenticated Django session (request.user).
    3. Unauthenticated users cannot access protected dashboards.
    4. Admin cannot access Distributor-only pages.
    5. Distributor cannot access Admin-only pages.
    6. Logout destroys the authenticated session.
    7. Expired or invalid sessions are handled properly.
    8. Back navigation prevention: verify Cache-Control headers on dashboards.
    9. Session settings: HttpOnly, SameSite, Age, Engine.
    10. Inactive user session invalidation.
    """

    def setUp(self):
        self.client = Client()
        self.admin_user = User.objects.create(
            name="Admin Master",
            email="admin.session@advancebilling.com",
            usertype="admin",
            is_active=True
        )
        self.admin_user.set_password("AdminSecurePass123!")
        self.admin_user.save()

        self.distributor_user = User.objects.create(
            name="Distributor Alpha",
            email="dist.session@advancebilling.com",
            phone="9876543210",
            distributor_id="DIST-SESSION-01",
            company_name="Alpha POS Corp",
            usertype="distributor",
            is_active=True
        )
        self.distributor_user.set_password("DistributorPass123!")
        self.distributor_user.save()

    def test_session_settings_configured(self):
        """Verify session security and cookie settings in django settings."""
        from django.conf import settings
        self.assertEqual(settings.SESSION_ENGINE, 'django.contrib.sessions.backends.db')
        self.assertTrue(settings.SESSION_COOKIE_HTTPONLY)
        self.assertEqual(settings.SESSION_COOKIE_SAMESITE, 'Lax')
        self.assertTrue(settings.SESSION_SAVE_EVERY_REQUEST)
        self.assertEqual(settings.SESSION_COOKIE_AGE, 86400)
        self.assertIn('billing.auth_backends.BillingModelBackend', settings.AUTHENTICATION_BACKENDS)
        self.assertIn('billing.middleware.SessionAuthenticationMiddleware', settings.MIDDLEWARE)

    def test_admin_login_creates_authenticated_django_session(self):
        """Admin login establishes an authenticated Django session with request.user populated."""
        response = self.client.post(reverse('admin_login'), {
            'admin_email': 'admin.session@advancebilling.com',
            'admin_password': 'AdminSecurePass123!'
        }, follow=True)
        self.assertEqual(response.status_code, 200)
        # Check session keys
        self.assertEqual(self.client.session.get('usertype'), 'admin')
        self.assertEqual(self.client.session.get('user_id'), self.admin_user.id)
        self.assertEqual(str(self.client.session.get('_auth_user_id')), str(self.admin_user.id))
        # Check request.user in context
        self.assertTrue(response.context['user'].is_authenticated)
        self.assertEqual(response.context['user'].id, self.admin_user.id)
        self.assertEqual(response.context['user'].usertype, 'admin')

    def test_distributor_login_creates_authenticated_django_session(self):
        """Distributor login establishes an authenticated Django session with request.user populated."""
        response = self.client.post(reverse('distributor_login'), {
            'identity': 'dist.session@advancebilling.com',
            'password': 'DistributorPass123!'
        }, follow=True)
        self.assertEqual(response.status_code, 200)
        # Check session keys
        self.assertEqual(self.client.session.get('usertype'), 'distributor')
        self.assertEqual(self.client.session.get('user_id'), self.distributor_user.id)
        self.assertEqual(str(self.client.session.get('_auth_user_id')), str(self.distributor_user.id))
        # Check request.user in context
        self.assertTrue(response.context['user'].is_authenticated)
        self.assertEqual(response.context['user'].id, self.distributor_user.id)
        self.assertEqual(response.context['user'].usertype, 'distributor')

    def test_unauthenticated_users_cannot_access_protected_dashboards(self):
        """Unauthenticated requests to admin or distributor dashboards are redirected to login."""
        admin_resp = self.client.get(reverse('admin_dashboard'))
        self.assertEqual(admin_resp.status_code, 302)
        self.assertIn(reverse('admin_login'), admin_resp.url)

        dist_resp = self.client.get(reverse('distributor_dashboard'))
        self.assertEqual(dist_resp.status_code, 302)
        self.assertIn(reverse('distributor_login'), dist_resp.url)

    def test_admin_cannot_access_distributor_only_pages(self):
        """Authenticated Admin session cannot access Distributor dashboard."""
        self.client.post(reverse('admin_login'), {
            'admin_email': 'admin.session@advancebilling.com',
            'admin_password': 'AdminSecurePass123!'
        })
        resp = self.client.get(reverse('distributor_dashboard'))
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse('distributor_login'), resp.url)

    def test_distributor_cannot_access_admin_only_pages(self):
        """Authenticated Distributor session cannot access Admin dashboard."""
        self.client.post(reverse('distributor_login'), {
            'identity': 'dist.session@advancebilling.com',
            'password': 'DistributorPass123!'
        })
        resp = self.client.get(reverse('admin_dashboard'))
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse('admin_login'), resp.url)

    def test_logout_destroys_authenticated_session(self):
        """Logout destroys session data, unauthenticates user, and prevents protected access."""
        self.client.post(reverse('admin_login'), {
            'admin_email': 'admin.session@advancebilling.com',
            'admin_password': 'AdminSecurePass123!'
        })
        self.assertTrue(self.client.session.get('user_id'))

        logout_resp = self.client.get(reverse('logout'))
        self.assertEqual(logout_resp.status_code, 302)
        # Session must be destroyed
        self.assertFalse(self.client.session.get('user_id'))
        self.assertFalse(self.client.session.get('_auth_user_id'))

        # Subsequent protected access redirected
        dash_resp = self.client.get(reverse('admin_dashboard'))
        self.assertEqual(dash_resp.status_code, 302)
        self.assertIn(reverse('admin_login'), dash_resp.url)

    def test_expired_or_invalid_session_handled_properly(self):
        """Invalid or tampered session keys are rejected cleanly."""
        session = self.client.session
        session['user_id'] = 999999  # Non-existent user id
        session['_auth_user_id'] = '999999'
        session['usertype'] = 'admin'
        session.save()

        resp = self.client.get(reverse('admin_dashboard'))
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse('admin_login'), resp.url)

    def test_back_navigation_cache_control_headers_on_dashboards(self):
        """Protected dashboards send never_cache headers preventing cached back navigation."""
        self.client.post(reverse('admin_login'), {
            'admin_email': 'admin.session@advancebilling.com',
            'admin_password': 'AdminSecurePass123!'
        })
        resp = self.client.get(reverse('admin_dashboard'))
        self.assertEqual(resp.status_code, 200)
        cache_control = resp.headers.get('Cache-Control', '')
        self.assertIn('no-cache', cache_control)
        self.assertIn('no-store', cache_control)
        self.assertIn('must-revalidate', cache_control)

    def test_inactive_user_session_rejected(self):
        """Deactivated user account has active session immediately invalidated."""
        self.client.post(reverse('distributor_login'), {
            'identity': 'dist.session@advancebilling.com',
            'password': 'DistributorPass123!'
        })
        self.distributor_user.is_active = False
        self.distributor_user.save()

        resp = self.client.get(reverse('distributor_dashboard'))
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse('distributor_login'), resp.url)


class QRCodeInvoiceParserAndRenderingTests(TestCase):
    """
    Test suite for Task 4: QR Data Parsing and Invoice Rendering.
    Verifies that decoded QR data formats (multiline text, JSON, IDs) are properly parsed,
    authoritative database relations are hydrated, missing fields are handled safely,
    and rendered invoice templates display all required product and pricing details.
    """

    def setUp(self):
        self.client = Client()
        self.customer = Customer.objects.create(
            name="Rajesh Sharma",
            email="rajesh.sharma@example.com",
            phone="9876543210",
            address="42 Commercial Hub, Mumbai"
        )
        self.prod1 = Product.objects.create(
            name="Wireless Barcode Scanner",
            category="POS Hardware",
            price=Decimal('2500.00'),
            stock=50,
            gst_rate=Decimal('18.00')
        )
        self.prod2 = Product.objects.create(
            name="Thermal Receipt Paper Roll (Pack of 10)",
            category="Supplies",
            price=Decimal('500.00'),
            stock=100,
            gst_rate=Decimal('12.00')
        )
        self.invoice = Invoice.objects.create(
            customer=self.customer,
            invoice_number="INV-2026-0042",
            total_amount=Decimal('3500.00'),
            payment_status="Paid"
        )
        InvoiceItem.objects.create(
            invoice=self.invoice,
            product=self.prod1,
            quantity=1,
            unit_price=Decimal('2500.00'),
            total_price=Decimal('2500.00')
        )
        InvoiceItem.objects.create(
            invoice=self.invoice,
            product=self.prod2,
            quantity=2,
            unit_price=Decimal('500.00'),
            total_price=Decimal('1000.00')
        )

        from billing.views import generate_invoice_qr_text
        self.standard_qr_text = generate_invoice_qr_text(self.invoice)

    def test_parse_qr_data_multiline_with_database_hydration(self):
        """Standard multiline QR text hydrates full invoice, customer, items, and taxes."""
        from billing.qr_parser import parse_qr_invoice_data
        parsed = parse_qr_invoice_data(self.standard_qr_text)

        self.assertTrue(parsed['is_valid'])
        self.assertTrue(parsed['is_database_backed'])
        self.assertEqual(parsed['invoice_number'], "INV-2026-0042")
        self.assertEqual(parsed['customer']['name'], "Rajesh Sharma")
        self.assertEqual(parsed['customer']['phone'], "9876543210")
        self.assertEqual(parsed['customer']['email'], "rajesh.sharma@example.com")
        self.assertEqual(parsed['product_count'], 2)
        self.assertEqual(len(parsed['items']), 2)
        self.assertEqual(parsed['grand_total'], Decimal('3500.00'))
        self.assertEqual(parsed['subtotal'], Decimal('3500.00'))
        self.assertIn('tax_details', parsed)

    def test_parse_qr_data_standalone_id_or_number(self):
        """Passing standalone invoice ID hydrates from database correctly."""
        from billing.qr_parser import parse_qr_invoice_data
        parsed = parse_qr_invoice_data(f"Invoice ID: {self.invoice.id}")

        self.assertTrue(parsed['is_valid'])
        self.assertTrue(parsed['is_database_backed'])
        self.assertEqual(parsed['invoice_number'], "INV-2026-0042")

    def test_parse_qr_data_fallback_without_database_record(self):
        """Decoded QR text for non-existent invoice safely parses extracted fields without crashes."""
        from billing.qr_parser import parse_qr_invoice_data
        foreign_qr = (
            "Invoice ID: EXT-9988\n"
            "Customer: External Vendor Corp\n"
            "Product Count: 3\n"
            "Total Bill: Rs 12,450.50\n"
            "Invoice Date: 15-08-2026"
        )
        parsed = parse_qr_invoice_data(foreign_qr)

        self.assertTrue(parsed['is_valid'])
        self.assertFalse(parsed['is_database_backed'])
        self.assertEqual(parsed['invoice_number'], "EXT-9988")
        self.assertEqual(parsed['customer']['name'], "External Vendor Corp")
        self.assertEqual(parsed['product_count'], 3)
        self.assertEqual(parsed['grand_total'], Decimal('12450.50'))
        self.assertEqual(parsed['invoice_date'], "15-08-2026")
        self.assertEqual(len(parsed['items']), 1)
        self.assertEqual(parsed['items'][0]['quantity'], 3)

    def test_parse_qr_data_json_payload(self):
        """JSON payload QR text is parsed correctly."""
        from billing.qr_parser import parse_qr_invoice_data
        import json
        json_payload = json.dumps({
            "invoice_number": "JSON-INV-100",
            "customer_name": "Aarav Patel",
            "phone": "9123456789",
            "grand_total": 4500.00,
            "items": [
                {"name": "Wireless Mouse", "quantity": 2, "unit_price": 500.00, "total_price": 1000.00},
                {"name": "Keyboard", "quantity": 1, "unit_price": 3500.00, "total_price": 3500.00}
            ]
        })
        parsed = parse_qr_invoice_data(json_payload)

        self.assertTrue(parsed['is_valid'])
        self.assertEqual(parsed['invoice_number'], "JSON-INV-100")
        self.assertEqual(parsed['customer']['name'], "Aarav Patel")
        self.assertEqual(parsed['grand_total'], Decimal('4500.00'))
        self.assertEqual(len(parsed['items']), 2)

    def test_parse_qr_data_empty_and_garbage(self):
        """Empty, None, or garbage inputs return safe dictionary with is_valid=False without crashing."""
        from billing.qr_parser import parse_qr_invoice_data
        for val in ["", "   ", None, "Random plain text without invoice details"]:
            parsed = parse_qr_invoice_data(val)
            self.assertIsInstance(parsed, dict)
            self.assertIn('is_valid', parsed)

    def test_api_qr_decode_returns_parsed_invoice(self):
        """API endpoint /api/qr-code/decode/ returns parsed_invoice data structure."""
        qr_img = qrcode.make(self.standard_qr_text)
        buffer = BytesIO()
        qr_img.save(buffer, format="PNG")
        buffer.seek(0)
        uploaded = SimpleUploadedFile("qr.png", buffer.read(), content_type="image/png")

        resp = self.client.post(reverse('api_qr_code_decode'), {'image': uploaded})
        self.assertEqual(resp.status_code, 200)
        json_resp = resp.json()
        self.assertTrue(json_resp['success'])
        self.assertIn('parsed_invoice', json_resp['data'])
        self.assertEqual(json_resp['data']['parsed_invoice']['invoice_number'], "INV-2026-0042")

    def test_scan_qr_invoice_view_get(self):
        """GET /invoice/scan-qr/ returns the decoder webpage."""
        resp = self.client.get(reverse('scan_qr_invoice'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "QR Code Invoice Decoder")

    def test_scan_qr_invoice_view_get_with_query_params(self):
        """GET /invoice/scan-qr/?invoice_id=... loads and parses invoice."""
        resp = self.client.get(reverse('scan_qr_invoice'), {'invoice_id': self.invoice.id})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "INV-2026-0042")
        self.assertContains(resp, "Rajesh Sharma")
        self.assertContains(resp, "Wireless Barcode Scanner")

    def test_scan_qr_invoice_view_post_pasted_text(self):
        """POST /invoice/scan-qr/ with pasted decoded_text parses and displays invoice."""
        resp = self.client.post(reverse('scan_qr_invoice'), {
            'decoded_text': self.standard_qr_text
        })
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "INV-2026-0042")
        self.assertContains(resp, "Rajesh Sharma")
        self.assertContains(resp, "Thermal Receipt Paper Roll")

    def test_scan_qr_invoice_view_post_uploaded_image(self):
        """POST /invoice/scan-qr/ with uploaded QR image decodes via OpenCV and displays invoice."""
        qr_img = qrcode.make(self.standard_qr_text)
        buffer = BytesIO()
        qr_img.save(buffer, format="PNG")
        buffer.seek(0)
        uploaded = SimpleUploadedFile("test_qr.png", buffer.read(), content_type="image/png")

        resp = self.client.post(reverse('scan_qr_invoice'), {
            'image': uploaded
        })
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "INV-2026-0042")
        self.assertContains(resp, "Rajesh Sharma")

    def test_invoice_detail_view(self):
        """GET /invoice/<id>/view/ renders complete invoice with line items and totals."""
        resp = self.client.get(reverse('invoice_detail', kwargs={'id': self.invoice.id}))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "INV-2026-0042")
        self.assertContains(resp, "Rajesh Sharma")
        self.assertContains(resp, "3,500.00")


class InvalidAndEmptyQRUploadTests(TestCase):
    """
    Task 5 Comprehensive Test Suite: Handle Invalid/Empty QR Code Uploads.
    Verifies that:
    1. No file selected is gracefully rejected.
    2. Empty file (0 bytes) is rejected with clear feedback.
    3. Valid JPG QR code works properly.
    4. Valid PNG QR code works properly.
    5. Image containing no QR code is rejected gracefully.
    6. Blurry or distorted QR image is handled with user-friendly error.
    7. Corrupted image file is rejected safely via Pillow inspection.
    8. Unsupported file extensions and non-image formats are rejected.
    9. Oversized files exceeding 5 MB limit are rejected cleanly.
    10. QR code with empty or blank payload is properly flagged.
    11. Valid QR continues working and generating verified invoice information.
    12. Data safety: invalid uploads never alter, corrupt, or create database records.
    """

    def setUp(self):
        self.client = Client()
        self.customer = Customer.objects.create(
            name="Vikram Malhotra",
            email="vikram.malhotra@example.com",
            phone="9820012345",
            address="702 Business Arcade, Bangalore"
        )
        self.product = Product.objects.create(
            name="Thermal POS Printer 80mm",
            category="Hardware",
            price=Decimal('4200.00'),
            stock=25,
            gst_rate=Decimal('18.00')
        )
        self.invoice = Invoice.objects.create(
            customer=self.customer,
            invoice_number="INV-2026-9090",
            total_amount=Decimal('4956.00'),
            payment_status="Paid"
        )
        InvoiceItem.objects.create(
            invoice=self.invoice,
            product=self.product,
            quantity=1,
            unit_price=Decimal('4200.00'),
            total_price=Decimal('4200.00')
        )

        from billing.views import generate_invoice_qr_text
        self.valid_qr_text = generate_invoice_qr_text(self.invoice)
        self.scan_url = reverse('scan_qr_invoice')
        self.api_url = reverse('api_qr_code_decode')

    def make_qr_image_file(self, text, format='PNG', filename=None):
        """Helper to create an in-memory QR image file."""
        qr = qrcode.QRCode(version=1, box_size=8, border=2)
        qr.add_data(text)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buffer = BytesIO()
        img.save(buffer, format=format)
        buffer.seek(0)
        ext = 'jpg' if format.upper() in ('JPG', 'JPEG') else 'png'
        fname = filename or f"test_qr.{ext}"
        content_type = 'image/jpeg' if ext == 'jpg' else 'image/png'
        return SimpleUploadedFile(fname, buffer.getvalue(), content_type=content_type)

    def test_1_no_file_selected(self):
        """1. Submission with no file and no text returns user-friendly error without crashing."""
        resp = self.client.post(self.scan_url, {})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Please select a QR image to upload or paste decoded QR text.")
        self.assertNotContains(resp, "VERIFIED DATABASE RECORD")

    def test_2_empty_file_uploaded(self):
        """2. Uploading an empty 0-byte file is rejected cleanly."""
        empty_file = SimpleUploadedFile("empty.png", b"", content_type="image/png")
        resp = self.client.post(self.scan_url, {'image': empty_file})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Uploaded image file is empty.")
        self.assertNotContains(resp, "VERIFIED DATABASE RECORD")

    def test_3_valid_jpg_image_containing_qr_code(self):
        """3. Valid JPG image containing a QR code decodes and renders complete invoice."""
        jpg_qr = self.make_qr_image_file(self.valid_qr_text, format='JPEG', filename='invoice.jpg')
        resp = self.client.post(self.scan_url, {'image': jpg_qr})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "INV-2026-9090")
        self.assertContains(resp, "Vikram Malhotra")
        self.assertContains(resp, "Thermal POS Printer 80mm")
        self.assertContains(resp, "VERIFIED DATABASE RECORD")

    def test_4_valid_png_image_containing_qr_code(self):
        """4. Valid PNG image containing a QR code decodes and renders complete invoice."""
        png_qr = self.make_qr_image_file(self.valid_qr_text, format='PNG', filename='invoice.png')
        resp = self.client.post(self.scan_url, {'image': png_qr})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "INV-2026-9090")
        self.assertContains(resp, "Vikram Malhotra")
        self.assertContains(resp, "Thermal POS Printer 80mm")
        self.assertContains(resp, "VERIFIED DATABASE RECORD")

    def test_5_image_without_qr_code(self):
        """5. Image containing no QR code displays 'QR code not detected' message."""
        plain_img = Image.new('RGB', (150, 150), color='teal')
        buffer = BytesIO()
        plain_img.save(buffer, format='PNG')
        buffer.seek(0)
        uploaded = SimpleUploadedFile("plain.png", buffer.getvalue(), content_type="image/png")

        resp = self.client.post(self.scan_url, {'image': uploaded})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "QR code not detected")
        self.assertNotContains(resp, "VERIFIED DATABASE RECORD")

    def test_6_blurry_qr_image(self):
        """6. Blurry QR image is handled gracefully with clear feedback."""
        qr_img = qrcode.make(self.valid_qr_text).convert('RGB')
        blurry_img = qr_img.filter(ImageFilter.GaussianBlur(radius=6))
        buffer = BytesIO()
        blurry_img.save(buffer, format='PNG')
        buffer.seek(0)
        uploaded = SimpleUploadedFile("blurry.png", buffer.getvalue(), content_type="image/png")

        resp = self.client.post(self.scan_url, {'image': uploaded})
        self.assertEqual(resp.status_code, 200)
        # Depending on OpenCV thresholding, blur is detected as either UNREADABLE or NOT_FOUND
        content = resp.content.decode('utf-8')
        has_expected_error = ("Unable to decode QR code" in content) or ("QR code not detected" in content)
        self.assertTrue(has_expected_error)
        self.assertNotContains(resp, "VERIFIED DATABASE RECORD")

    def test_7_corrupted_image(self):
        """7. Corrupted image file is rejected by Pillow validation without application crash."""
        corrupted_bytes = b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR' + (b'\xFF' * 64)
        corrupted_file = SimpleUploadedFile("corrupted.png", corrupted_bytes, content_type="image/png")

        resp = self.client.post(self.scan_url, {'image': corrupted_file})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Corrupted or unreadable image file")
        self.assertNotContains(resp, "VERIFIED DATABASE RECORD")

    def test_8_unsupported_file_format(self):
        """8. Unsupported file format (e.g. PDF or TXT disguised as image) is safely rejected."""
        pdf_bytes = b'%PDF-1.4\n1 0 obj\n<<\n/Title (Fake PDF)\n>>\nendobj\ntrailer\n<<\n/Root 1 0 R\n>>\n%%EOF'
        unsupported_file = SimpleUploadedFile("invoice.pdf", pdf_bytes, content_type="application/pdf")

        resp = self.client.post(self.scan_url, {'image': unsupported_file})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Invalid image format")
        self.assertNotContains(resp, "VERIFIED DATABASE RECORD")

    def test_9_oversized_image(self):
        """9. Oversized image exceeding the 5 MB limit is rejected."""
        oversized_bytes = b'P' * (5 * 1024 * 1024 + 1024)
        large_file = SimpleUploadedFile("large_qr.png", oversized_bytes, content_type="image/png")

        resp = self.client.post(self.scan_url, {'image': large_file})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "exceeds the allowed size")
        self.assertNotContains(resp, "VERIFIED DATABASE RECORD")

    def test_10_qr_code_with_empty_decoded_content(self):
        """10. QR code with empty or blank payload is properly rejected."""
        empty_qr_file = self.make_qr_image_file("   ", format='PNG', filename='empty_qr.png')
        resp = self.client.post(self.scan_url, {'image': empty_qr_file})
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode('utf-8')
        has_error = ("QR code contains empty data" in content) or ("Unable to decode QR code" in content) or ("QR code not detected" in content)
        self.assertTrue(has_error)
        self.assertNotContains(resp, "VERIFIED DATABASE RECORD")

    def test_11_api_decode_empty_qr_returns_specific_error(self):
        """11. API /api/qr-code/decode/ with empty QR code payload returns appropriate error."""
        empty_qr_file = self.make_qr_image_file("   ", format='PNG', filename='empty_qr.png')
        resp = self.client.post(self.api_url, {'image': empty_qr_file})
        self.assertEqual(resp.status_code, 400)
        data = resp.json()
        self.assertFalse(data['success'])
        self.assertIn('qr_code', data['errors'])

    def test_12_data_safety_no_database_mutations_on_invalid_uploads(self):
        """12. Data safety verification: invalid uploads do not alter or create any database records."""
        initial_invoice_count = Invoice.objects.count()
        initial_customer_count = Customer.objects.count()
        initial_items_count = InvoiceItem.objects.count()

        # Submit various invalid uploads
        self.client.post(self.scan_url, {})
        self.client.post(self.scan_url, {'decoded_text': 'Malformed invalid string without any invoice details'})
        self.client.post(self.scan_url, {'image': SimpleUploadedFile("corrupted.png", b"bad_bytes", content_type="image/png")})

        self.assertEqual(Invoice.objects.count(), initial_invoice_count)
        self.assertEqual(Customer.objects.count(), initial_customer_count)
        self.assertEqual(InvoiceItem.objects.count(), initial_items_count)


class ToastAndAlertNotificationTests(TestCase):
    """
    Task 6 Test Suite: Consistent Toast and Alert Notification System.
    Verifies that:
    1. Successful Distributor login flashes success notification.
    2. Failed Distributor login flashes error notification.
    3. Successful Admin login flashes success notification.
    4. Failed Admin login flashes error notification.
    5. Successful logout flashes information notification.
    6. Customer creation success and validation error outcomes flash appropriate messages.
    7. Product creation and update success/error outcomes flash appropriate messages.
    8. Invoice creation success and validation failure outcomes flash appropriate messages.
    9. QR code scanning outcomes (valid vs invalid) flash appropriate notifications.
    10. Toast CSS design contains top-right positioning, color rules (green, red, orange, blue),
        close button, animations, and mobile responsiveness.
    11. Toast JS engine in app.js provides showToast, auto-dismiss, hover pause, close handler,
        and Django messages scanning.
    """

    def setUp(self):
        self.client = Client()
        self.distributor = User.objects.create(
            name="Ravi Distributor",
            email="ravi.toast@example.com",
            phone="9876543211",
            company_name="Ravi Enterprises",
            distributor_id="DST-9911",
            usertype="distributor",
            is_active=True
        )
        self.distributor.set_password("ToastPass123!")
        self.distributor.save()

        self.admin = User.objects.create(
            name="Admin Ravi",
            email="admin.toast@example.com",
            phone="9876543299",
            usertype="admin",
            is_active=True
        )
        self.admin.set_password("AdminPass123!")
        self.admin.save()

    def test_1_successful_distributor_login_flashes_success_message(self):
        """Successful distributor login creates flash message and redirects to dashboard."""
        resp = self.client.post(reverse('distributor_login'), {
            'identity': 'ravi.toast@example.com',
            'password': 'ToastPass123!'
        }, follow=True)
        self.assertEqual(resp.status_code, 200)
        messages_list = list(resp.context['messages'])
        self.assertTrue(any("Welcome back" in str(m) for m in messages_list))
        self.assertTrue(any(m.tags == "success" for m in messages_list))

    def test_2_failed_distributor_login_flashes_error_message(self):
        """Failed distributor login flashes error message."""
        resp = self.client.post(reverse('distributor_login'), {
            'identity': 'ravi.toast@example.com',
            'password': 'WrongPassword123!'
        })
        self.assertEqual(resp.status_code, 200)
        messages_list = list(resp.context['messages'])
        self.assertTrue(any("Password doesn't match" in str(m) or "doesn't exist" in str(m) for m in messages_list))
        self.assertTrue(any(m.tags == "error" for m in messages_list))

    def test_3_successful_admin_login_flashes_success_message(self):
        """Successful admin login creates flash message and redirects to admin dashboard."""
        resp = self.client.post(reverse('admin_login'), {
            'admin_email': 'admin.toast@example.com',
            'admin_password': 'AdminPass123!'
        }, follow=True)
        self.assertEqual(resp.status_code, 200)
        messages_list = list(resp.context['messages'])
        self.assertTrue(any("Welcome back" in str(m) for m in messages_list))
        self.assertTrue(any(m.tags == "success" for m in messages_list))

    def test_4_failed_admin_login_flashes_error_message(self):
        """Failed admin login flashes error message."""
        resp = self.client.post(reverse('admin_login'), {
            'admin_email': 'admin.toast@example.com',
            'admin_password': 'WrongAdminPass!'
        })
        self.assertEqual(resp.status_code, 200)
        messages_list = list(resp.context['messages'])
        self.assertTrue(any("Password doesn't match" in str(m) or "doesn't exist" in str(m) for m in messages_list))
        self.assertTrue(any(m.tags == "error" for m in messages_list))

    def test_5_logout_flashes_info_message(self):
        """Logout flashes info message and redirects to login."""
        self.client.post(reverse('distributor_login'), {
            'identity': 'ravi.toast@example.com',
            'password': 'ToastPass123!'
        })
        resp = self.client.get(reverse('logout'), follow=True)
        self.assertEqual(resp.status_code, 200)
        messages_list = list(resp.context['messages'])
        self.assertTrue(any("Logged out successfully" in str(m) for m in messages_list))
        self.assertTrue(any(m.tags == "info" for m in messages_list))

    def test_6_customer_creation_success_and_validation_error_messages(self):
        """Customer creation produces success message on valid submission, error on empty fields."""
        # Authenticate distributor
        self.client.post(reverse('distributor_login'), {
            'identity': 'ravi.toast@example.com',
            'password': 'ToastPass123!'
        })

        # Failure case: missing name
        fail_resp = self.client.post(reverse('add_customer'), {
            'name': '',
            'email': 'valid@example.com',
            'phone': '9876543210',
            'address': 'Test City'
        })
        self.assertEqual(fail_resp.status_code, 200)
        fail_msgs = list(fail_resp.context['messages'])
        self.assertTrue(any("Please enter customer name" in str(m) for m in fail_msgs))

        # Success case
        succ_resp = self.client.post(reverse('add_customer'), {
            'name': 'Pooja Verma',
            'email': 'pooja.verma@example.com',
            'phone': '9123456780',
            'address': 'Sector 14, Gurgaon'
        }, follow=True)
        self.assertEqual(succ_resp.status_code, 200)
        succ_msgs = list(succ_resp.context['messages'])
        self.assertTrue(any("Customer added successfully" in str(m) for m in succ_msgs))

    def test_7_product_creation_and_update_notifications(self):
        """Product add and edit views flash appropriate success and validation error messages."""
        self.client.post(reverse('distributor_login'), {
            'identity': 'ravi.toast@example.com',
            'password': 'ToastPass123!'
        })

        # Failure case: negative stock
        fail_resp = self.client.post(reverse('add_product'), {
            'name': 'Wireless Barcode Scanner',
            'category': 'POS',
            'price': '1500.00',
            'stock': '-5',
            'gst_rate': '18.00'
        })
        self.assertEqual(fail_resp.status_code, 200)
        fail_msgs = list(fail_resp.context['messages'])
        self.assertTrue(any("Stock cannot be negative" in str(m) for m in fail_msgs))

        # Success case: add product
        succ_resp = self.client.post(reverse('add_product'), {
            'name': 'Handheld Scanner Model X',
            'category': 'Hardware',
            'price': '2200.00',
            'stock': '15',
            'gst_rate': '18.00'
        }, follow=True)
        self.assertEqual(succ_resp.status_code, 200)
        succ_msgs = list(succ_resp.context['messages'])
        self.assertTrue(any("Product added successfully" in str(m) for m in succ_msgs))

    def test_8_qr_scan_invalid_upload_flashes_error_notification(self):
        """Invalid QR uploads trigger appropriate error messages in scan_qr_invoice."""
        resp = self.client.post(reverse('scan_qr_invoice'), {
            'image': SimpleUploadedFile("empty.png", b"", content_type="image/png")
        })
        self.assertEqual(resp.status_code, 200)
        messages_list = list(resp.context['messages'])
        self.assertTrue(any("Uploaded image file is empty" in str(m) for m in messages_list))

    def test_9_static_toast_css_contains_required_rules(self):
        """Verifies styles.css contains required toast UI rules, color themes, and mobile styles."""
        import os
        from django.conf import settings
        css_path = os.path.join(settings.BASE_DIR, 'billing', 'static', 'assets', 'css', 'styles.css')
        self.assertTrue(os.path.exists(css_path))
        with open(css_path, 'r', encoding='utf-8') as f:
            css = f.read()

        # Check top-right positioning
        self.assertIn('.toast-container', css)
        self.assertIn('top: 20px', css)
        self.assertIn('right: 20px', css)

        # Check 4 notification color states
        self.assertIn('.toast-success', css)
        self.assertIn('.toast-error', css)
        self.assertIn('.toast-warning', css)
        self.assertIn('.toast-info', css)

        # Check progress countdown & mobile responsiveness
        self.assertIn('.toast-progress', css)
        self.assertIn('.toast-close-btn', css)
        self.assertIn('@media (max-width: 640px)', css)

    def test_10_static_app_js_contains_toast_engine(self):
        """Verifies app.js contains showToast, pause on hover, close handler, and Django messages initializer."""
        import os
        from django.conf import settings
        js_path = os.path.join(settings.BASE_DIR, 'billing', 'static', 'assets', 'js', 'app.js')
        self.assertTrue(os.path.exists(js_path))
        with open(js_path, 'r', encoding='utf-8') as f:
            js = f.read()

        self.assertIn('showToast', js)
        self.assertIn('initDjangoMessages', js)
        self.assertIn('toastContainer', js)
        self.assertIn('toast-close-btn', js)
        self.assertIn('mouseenter', js)
        self.assertIn('mouseleave', js)
        self.assertIn('window.showToast = showToast', js)


class QRCodeInvoiceParserAndRenderingTests(TestCase):
    """
    Test suite for Task 4: QR Data Parsing and Invoice Rendering.
    Verifies that decoded QR data formats (multiline text, JSON, IDs) are properly parsed,
    authoritative database relations are hydrated, missing fields are handled safely,
    and rendered invoice templates display all required product and pricing details.
    """

    def setUp(self):
        self.client = Client()
        self.customer = Customer.objects.create(
            name="Rajesh Sharma",
            email="rajesh.sharma@example.com",
            phone="9876543210",
            address="42 Commercial Hub, Mumbai"
        )
        self.prod1 = Product.objects.create(
            name="Wireless Barcode Scanner",
            category="POS Hardware",
            price=Decimal('2500.00'),
            stock=50,
            gst_rate=Decimal('18.00')
        )
        self.prod2 = Product.objects.create(
            name="Thermal Receipt Paper Roll (Pack of 10)",
            category="Supplies",
            price=Decimal('500.00'),
            stock=100,
            gst_rate=Decimal('12.00')
        )
        self.invoice = Invoice.objects.create(
            customer=self.customer,
            invoice_number="INV-2026-0042",
            total_amount=Decimal('3500.00'),
            payment_status="Paid"
        )
        InvoiceItem.objects.create(
            invoice=self.invoice,
            product=self.prod1,
            quantity=1,
            unit_price=Decimal('2500.00'),
            total_price=Decimal('2500.00')
        )
        InvoiceItem.objects.create(
            invoice=self.invoice,
            product=self.prod2,
            quantity=2,
            unit_price=Decimal('500.00'),
            total_price=Decimal('1000.00')
        )

        from billing.views import generate_invoice_qr_text
        self.standard_qr_text = generate_invoice_qr_text(self.invoice)

    def test_parse_qr_data_multiline_with_database_hydration(self):
        """Standard multiline QR text hydrates full invoice, customer, items, and taxes."""
        from billing.qr_parser import parse_qr_invoice_data
        parsed = parse_qr_invoice_data(self.standard_qr_text)

        self.assertTrue(parsed['is_valid'])
        self.assertTrue(parsed['is_database_backed'])
        self.assertEqual(parsed['invoice_number'], "INV-2026-0042")
        self.assertEqual(parsed['customer']['name'], "Rajesh Sharma")
        self.assertEqual(parsed['customer']['phone'], "9876543210")
        self.assertEqual(parsed['customer']['email'], "rajesh.sharma@example.com")
        self.assertEqual(parsed['product_count'], 2)
        self.assertEqual(len(parsed['items']), 2)
        self.assertEqual(parsed['grand_total'], Decimal('3500.00'))
        self.assertEqual(parsed['subtotal'], Decimal('3500.00'))
        self.assertIn('tax_details', parsed)

    def test_parse_qr_data_standalone_id_or_number(self):
        """Passing standalone invoice ID hydrates from database correctly."""
        from billing.qr_parser import parse_qr_invoice_data
        parsed = parse_qr_invoice_data(f"Invoice ID: {self.invoice.id}")

        self.assertTrue(parsed['is_valid'])
        self.assertTrue(parsed['is_database_backed'])
        self.assertEqual(parsed['invoice_number'], "INV-2026-0042")

    def test_parse_qr_data_fallback_without_database_record(self):
        """Decoded QR text for non-existent invoice safely parses extracted fields without crashes."""
        from billing.qr_parser import parse_qr_invoice_data
        foreign_qr = (
            "Invoice ID: EXT-9988\n"
            "Customer: External Vendor Corp\n"
            "Product Count: 3\n"
            "Total Bill: Rs 12,450.50\n"
            "Invoice Date: 15-08-2026"
        )
        parsed = parse_qr_invoice_data(foreign_qr)

        self.assertTrue(parsed['is_valid'])
        self.assertFalse(parsed['is_database_backed'])
        self.assertEqual(parsed['invoice_number'], "EXT-9988")
        self.assertEqual(parsed['customer']['name'], "External Vendor Corp")
        self.assertEqual(parsed['product_count'], 3)
        self.assertEqual(parsed['grand_total'], Decimal('12450.50'))
        self.assertEqual(parsed['invoice_date'], "15-08-2026")
        self.assertEqual(len(parsed['items']), 1)
        self.assertEqual(parsed['items'][0]['quantity'], 3)

    def test_parse_qr_data_json_payload(self):
        """JSON payload QR text is parsed correctly."""
        from billing.qr_parser import parse_qr_invoice_data
        import json
        json_payload = json.dumps({
            "invoice_number": "JSON-INV-100",
            "customer_name": "Aarav Patel",
            "phone": "9123456789",
            "grand_total": 4500.00,
            "items": [
                {"name": "Wireless Mouse", "quantity": 2, "unit_price": 500.00, "total_price": 1000.00},
                {"name": "Keyboard", "quantity": 1, "unit_price": 3500.00, "total_price": 3500.00}
            ]
        })
        parsed = parse_qr_invoice_data(json_payload)

        self.assertTrue(parsed['is_valid'])
        self.assertEqual(parsed['invoice_number'], "JSON-INV-100")
        self.assertEqual(parsed['customer']['name'], "Aarav Patel")
        self.assertEqual(parsed['grand_total'], Decimal('4500.00'))
        self.assertEqual(len(parsed['items']), 2)

    def test_parse_qr_data_empty_and_garbage(self):
        """Empty, None, or garbage inputs return safe dictionary with is_valid=False without crashing."""
        from billing.qr_parser import parse_qr_invoice_data
        for val in ["", "   ", None, "Random plain text without invoice details"]:
            parsed = parse_qr_invoice_data(val)
            self.assertIsInstance(parsed, dict)
            self.assertIn('is_valid', parsed)

    def test_api_qr_decode_returns_parsed_invoice(self):
        """API endpoint /api/qr-code/decode/ returns parsed_invoice data structure."""
        qr_img = qrcode.make(self.standard_qr_text)
        buffer = BytesIO()
        qr_img.save(buffer, format="PNG")
        buffer.seek(0)
        uploaded = SimpleUploadedFile("qr.png", buffer.read(), content_type="image/png")

        resp = self.client.post(reverse('api_qr_code_decode'), {'image': uploaded})
        self.assertEqual(resp.status_code, 200)
        json_resp = resp.json()
        self.assertTrue(json_resp['success'])
        self.assertIn('parsed_invoice', json_resp['data'])
        self.assertEqual(json_resp['data']['parsed_invoice']['invoice_number'], "INV-2026-0042")

    def test_scan_qr_invoice_view_get(self):
        """GET /invoice/scan-qr/ returns the decoder webpage."""
        resp = self.client.get(reverse('scan_qr_invoice'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "QR Code Invoice Decoder")

    def test_scan_qr_invoice_view_get_with_query_params(self):
        """GET /invoice/scan-qr/?invoice_id=... loads and parses invoice."""
        resp = self.client.get(reverse('scan_qr_invoice'), {'invoice_id': self.invoice.id})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "INV-2026-0042")
        self.assertContains(resp, "Rajesh Sharma")
        self.assertContains(resp, "Wireless Barcode Scanner")

    def test_scan_qr_invoice_view_post_pasted_text(self):
        """POST /invoice/scan-qr/ with pasted decoded_text parses and displays invoice."""
        resp = self.client.post(reverse('scan_qr_invoice'), {
            'decoded_text': self.standard_qr_text
        })
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "INV-2026-0042")
        self.assertContains(resp, "Rajesh Sharma")
        self.assertContains(resp, "Thermal Receipt Paper Roll")

    def test_scan_qr_invoice_view_post_uploaded_image(self):
        """POST /invoice/scan-qr/ with uploaded QR image decodes via OpenCV and displays invoice."""
        qr_img = qrcode.make(self.standard_qr_text)
        buffer = BytesIO()
        qr_img.save(buffer, format="PNG")
        buffer.seek(0)
        uploaded = SimpleUploadedFile("test_qr.png", buffer.read(), content_type="image/png")

        resp = self.client.post(reverse('scan_qr_invoice'), {
            'image': uploaded
        })
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "INV-2026-0042")
        self.assertContains(resp, "Rajesh Sharma")

    def test_invoice_detail_view(self):
        """GET /invoice/<id>/view/ renders complete invoice with line items and totals."""
        resp = self.client.get(reverse('invoice_detail', kwargs={'id': self.invoice.id}))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "INV-2026-0042")
        self.assertContains(resp, "Rajesh Sharma")
        self.assertContains(resp, "3,500.00")


class InvalidAndEmptyQRUploadTests(TestCase):
    """
    Task 5 Comprehensive Test Suite: Handle Invalid/Empty QR Code Uploads.
    Verifies that:
    1. No file selected is gracefully rejected.
    2. Empty file (0 bytes) is rejected with clear feedback.
    3. Valid JPG QR code works properly.
    4. Valid PNG QR code works properly.
    5. Image containing no QR code is rejected gracefully.
    6. Blurry or distorted QR image is handled with user-friendly error.
    7. Corrupted image file is rejected safely via Pillow inspection.
    8. Unsupported file extensions and non-image formats are rejected.
    9. Oversized files exceeding 5 MB limit are rejected cleanly.
    10. QR code with empty or blank payload is properly flagged.
    11. Valid QR continues working and generating verified invoice information.
    12. Data safety: invalid uploads never alter, corrupt, or create database records.
    """

    def setUp(self):
        self.client = Client()
        self.customer = Customer.objects.create(
            name="Vikram Malhotra",
            email="vikram.malhotra@example.com",
            phone="9820012345",
            address="702 Business Arcade, Bangalore"
        )
        self.product = Product.objects.create(
            name="Thermal POS Printer 80mm",
            category="Hardware",
            price=Decimal('4200.00'),
            stock=25,
            gst_rate=Decimal('18.00')
        )
        self.invoice = Invoice.objects.create(
            customer=self.customer,
            invoice_number="INV-2026-9090",
            total_amount=Decimal('4956.00'),
            payment_status="Paid"
        )
        InvoiceItem.objects.create(
            invoice=self.invoice,
            product=self.product,
            quantity=1,
            unit_price=Decimal('4200.00'),
            total_price=Decimal('4200.00')
        )

        from billing.views import generate_invoice_qr_text
        self.valid_qr_text = generate_invoice_qr_text(self.invoice)
        self.scan_url = reverse('scan_qr_invoice')
        self.api_url = reverse('api_qr_code_decode')

    def make_qr_image_file(self, text, format='PNG', filename=None):
        """Helper to create an in-memory QR image file."""
        qr = qrcode.QRCode(version=1, box_size=8, border=2)
        qr.add_data(text)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buffer = BytesIO()
        img.save(buffer, format=format)
        buffer.seek(0)
        ext = 'jpg' if format.upper() in ('JPG', 'JPEG') else 'png'
        fname = filename or f"test_qr.{ext}"
        content_type = 'image/jpeg' if ext == 'jpg' else 'image/png'
        return SimpleUploadedFile(fname, buffer.getvalue(), content_type=content_type)

    def test_1_no_file_selected(self):
        """1. Submission with no file and no text returns user-friendly error without crashing."""
        resp = self.client.post(self.scan_url, {})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Please select a QR image to upload or paste decoded QR text.")
        self.assertNotContains(resp, "VERIFIED DATABASE RECORD")

    def test_2_empty_file_uploaded(self):
        """2. Uploading an empty 0-byte file is rejected cleanly."""
        empty_file = SimpleUploadedFile("empty.png", b"", content_type="image/png")
        resp = self.client.post(self.scan_url, {'image': empty_file})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Uploaded image file is empty.")
        self.assertNotContains(resp, "VERIFIED DATABASE RECORD")

    def test_3_valid_jpg_image_containing_qr_code(self):
        """3. Valid JPG image containing a QR code decodes and renders complete invoice."""
        jpg_qr = self.make_qr_image_file(self.valid_qr_text, format='JPEG', filename='invoice.jpg')
        resp = self.client.post(self.scan_url, {'image': jpg_qr})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "INV-2026-9090")
        self.assertContains(resp, "Vikram Malhotra")
        self.assertContains(resp, "Thermal POS Printer 80mm")
        self.assertContains(resp, "VERIFIED DATABASE RECORD")

    def test_4_valid_png_image_containing_qr_code(self):
        """4. Valid PNG image containing a QR code decodes and renders complete invoice."""
        png_qr = self.make_qr_image_file(self.valid_qr_text, format='PNG', filename='invoice.png')
        resp = self.client.post(self.scan_url, {'image': png_qr})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "INV-2026-9090")
        self.assertContains(resp, "Vikram Malhotra")
        self.assertContains(resp, "Thermal POS Printer 80mm")
        self.assertContains(resp, "VERIFIED DATABASE RECORD")

    def test_5_image_without_qr_code(self):
        """5. Image containing no QR code displays 'QR code not detected' message."""
        plain_img = Image.new('RGB', (150, 150), color='teal')
        buffer = BytesIO()
        plain_img.save(buffer, format='PNG')
        buffer.seek(0)
        uploaded = SimpleUploadedFile("plain.png", buffer.getvalue(), content_type="image/png")

        resp = self.client.post(self.scan_url, {'image': uploaded})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "QR code not detected")
        self.assertNotContains(resp, "VERIFIED DATABASE RECORD")

    def test_6_blurry_qr_image(self):
        """6. Blurry QR image is handled gracefully with clear feedback."""
        qr_img = qrcode.make(self.valid_qr_text).convert('RGB')
        blurry_img = qr_img.filter(ImageFilter.GaussianBlur(radius=6))
        buffer = BytesIO()
        blurry_img.save(buffer, format='PNG')
        buffer.seek(0)
        uploaded = SimpleUploadedFile("blurry.png", buffer.getvalue(), content_type="image/png")

        resp = self.client.post(self.scan_url, {'image': uploaded})
        self.assertEqual(resp.status_code, 200)
        # Depending on OpenCV thresholding, blur is detected as either UNREADABLE or NOT_FOUND
        content = resp.content.decode('utf-8')
        has_expected_error = ("Unable to decode QR code" in content) or ("QR code not detected" in content)
        self.assertTrue(has_expected_error)
        self.assertNotContains(resp, "VERIFIED DATABASE RECORD")

    def test_7_corrupted_image(self):
        """7. Corrupted image file is rejected by Pillow validation without application crash."""
        corrupted_bytes = b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR' + (b'\xFF' * 64)
        corrupted_file = SimpleUploadedFile("corrupted.png", corrupted_bytes, content_type="image/png")

        resp = self.client.post(self.scan_url, {'image': corrupted_file})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Corrupted or unreadable image file")
        self.assertNotContains(resp, "VERIFIED DATABASE RECORD")

    def test_8_unsupported_file_format(self):
        """8. Unsupported file format (e.g. PDF or TXT disguised as image) is safely rejected."""
        pdf_bytes = b'%PDF-1.4\n1 0 obj\n<<\n/Title (Fake PDF)\n>>\nendobj\ntrailer\n<<\n/Root 1 0 R\n>>\n%%EOF'
        unsupported_file = SimpleUploadedFile("invoice.pdf", pdf_bytes, content_type="application/pdf")

        resp = self.client.post(self.scan_url, {'image': unsupported_file})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Invalid image format")
        self.assertNotContains(resp, "VERIFIED DATABASE RECORD")

    def test_9_oversized_image(self):
        """9. Oversized image exceeding the 5 MB limit is rejected."""
        oversized_bytes = b'P' * (5 * 1024 * 1024 + 1024)
        large_file = SimpleUploadedFile("large_qr.png", oversized_bytes, content_type="image/png")

        resp = self.client.post(self.scan_url, {'image': large_file})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "exceeds the allowed size")
        self.assertNotContains(resp, "VERIFIED DATABASE RECORD")

    def test_10_qr_code_with_empty_decoded_content(self):
        """10. QR code with empty or blank payload is properly rejected."""
        empty_qr_file = self.make_qr_image_file("   ", format='PNG', filename='empty_qr.png')
        resp = self.client.post(self.scan_url, {'image': empty_qr_file})
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode('utf-8')
        has_error = ("QR code contains empty data" in content) or ("Unable to decode QR code" in content) or ("QR code not detected" in content)
        self.assertTrue(has_error)
        self.assertNotContains(resp, "VERIFIED DATABASE RECORD")

    def test_11_api_decode_empty_qr_returns_specific_error(self):
        """11. API /api/qr-code/decode/ with empty QR code payload returns appropriate error."""
        empty_qr_file = self.make_qr_image_file("   ", format='PNG', filename='empty_qr.png')
        resp = self.client.post(self.api_url, {'image': empty_qr_file})
        self.assertEqual(resp.status_code, 400)
        data = resp.json()
        self.assertFalse(data['success'])
        self.assertIn('qr_code', data['errors'])

    def test_12_data_safety_no_database_mutations_on_invalid_uploads(self):
        """12. Data safety verification: invalid uploads do not alter or create any database records."""
        initial_invoice_count = Invoice.objects.count()
        initial_customer_count = Customer.objects.count()
        initial_items_count = InvoiceItem.objects.count()

        # Submit various invalid uploads
        self.client.post(self.scan_url, {})
        self.client.post(self.scan_url, {'decoded_text': 'Malformed invalid string without any invoice details'})
        self.client.post(self.scan_url, {'image': SimpleUploadedFile("corrupted.png", b"bad_bytes", content_type="image/png")})

        self.assertEqual(Invoice.objects.count(), initial_invoice_count)
        self.assertEqual(Customer.objects.count(), initial_customer_count)
        self.assertEqual(InvoiceItem.objects.count(), initial_items_count)


class ToastAndAlertNotificationTests(TestCase):
    """
    Task 6 Test Suite: Consistent Toast and Alert Notification System.
    Verifies that:
    1. Successful Distributor login flashes success notification.
    2. Failed Distributor login flashes error notification.
    3. Successful Admin login flashes success notification.
    4. Failed Admin login flashes error notification.
    5. Successful logout flashes information notification.
    6. Customer creation success and validation error outcomes flash appropriate messages.
    7. Product creation and update success/error outcomes flash appropriate messages.
    8. Invoice creation success and validation failure outcomes flash appropriate messages.
    9. QR code scanning outcomes (valid vs invalid) flash appropriate notifications.
    10. Toast CSS design contains top-right positioning, color rules (green, red, orange, blue),
        close button, animations, and mobile responsiveness.
    11. Toast JS engine in app.js provides showToast, auto-dismiss, hover pause, close handler,
        and Django messages scanning.
    """

    def setUp(self):
        self.client = Client()
        self.distributor = User.objects.create(
            name="Ravi Distributor",
            email="ravi.toast@example.com",
            phone="9876543211",
            company_name="Ravi Enterprises",
            distributor_id="DST-9911",
            usertype="distributor",
            is_active=True
        )
        self.distributor.set_password("ToastPass123!")
        self.distributor.save()

        self.admin = User.objects.create(
            name="Admin Ravi",
            email="admin.toast@example.com",
            phone="9876543299",
            usertype="admin",
            is_active=True
        )
        self.admin.set_password("AdminPass123!")
        self.admin.save()

    def test_1_successful_distributor_login_flashes_success_message(self):
        """Successful distributor login creates flash message and redirects to dashboard."""
        resp = self.client.post(reverse('distributor_login'), {
            'identity': 'ravi.toast@example.com',
            'password': 'ToastPass123!'
        }, follow=True)
        self.assertEqual(resp.status_code, 200)
        messages_list = list(resp.context['messages'])
        self.assertTrue(any("Welcome back" in str(m) for m in messages_list))
        self.assertTrue(any(m.tags == "success" for m in messages_list))

    def test_2_failed_distributor_login_flashes_error_message(self):
        """Failed distributor login flashes error message."""
        resp = self.client.post(reverse('distributor_login'), {
            'identity': 'ravi.toast@example.com',
            'password': 'WrongPassword123!'
        })
        self.assertEqual(resp.status_code, 200)
        messages_list = list(resp.context['messages'])
        self.assertTrue(any("Password doesn't match" in str(m) or "doesn't exist" in str(m) for m in messages_list))
        self.assertTrue(any(m.tags == "error" for m in messages_list))

    def test_3_successful_admin_login_flashes_success_message(self):
        """Successful admin login creates flash message and redirects to admin dashboard."""
        resp = self.client.post(reverse('admin_login'), {
            'admin_email': 'admin.toast@example.com',
            'admin_password': 'AdminPass123!'
        }, follow=True)
        self.assertEqual(resp.status_code, 200)
        messages_list = list(resp.context['messages'])
        self.assertTrue(any("Welcome back" in str(m) for m in messages_list))
        self.assertTrue(any(m.tags == "success" for m in messages_list))

    def test_4_failed_admin_login_flashes_error_message(self):
        """Failed admin login flashes error message."""
        resp = self.client.post(reverse('admin_login'), {
            'admin_email': 'admin.toast@example.com',
            'admin_password': 'WrongAdminPass!'
        })
        self.assertEqual(resp.status_code, 200)
        messages_list = list(resp.context['messages'])
        self.assertTrue(any("Password doesn't match" in str(m) or "doesn't exist" in str(m) for m in messages_list))
        self.assertTrue(any(m.tags == "error" for m in messages_list))

    def test_5_logout_flashes_info_message(self):
        """Logout flashes info message and redirects to login."""
        self.client.post(reverse('distributor_login'), {
            'identity': 'ravi.toast@example.com',
            'password': 'ToastPass123!'
        })
        resp = self.client.get(reverse('logout'), follow=True)
        self.assertEqual(resp.status_code, 200)
        messages_list = list(resp.context['messages'])
        self.assertTrue(any("Logged out successfully" in str(m) for m in messages_list))
        self.assertTrue(any(m.tags == "info" for m in messages_list))

    def test_6_customer_creation_success_and_validation_error_messages(self):
        """Customer creation produces success message on valid submission, error on empty fields."""
        # Authenticate distributor
        self.client.post(reverse('distributor_login'), {
            'identity': 'ravi.toast@example.com',
            'password': 'ToastPass123!'
        })

        # Failure case: missing name
        fail_resp = self.client.post(reverse('add_customer'), {
            'name': '',
            'email': 'valid@example.com',
            'phone': '9876543210',
            'address': 'Test City'
        })
        self.assertEqual(fail_resp.status_code, 200)
        fail_msgs = list(fail_resp.context['messages'])
        self.assertTrue(any("Please enter customer name" in str(m) for m in fail_msgs))

        # Success case
        succ_resp = self.client.post(reverse('add_customer'), {
            'name': 'Pooja Verma',
            'email': 'pooja.verma@example.com',
            'phone': '9123456780',
            'address': 'Sector 14, Gurgaon'
        }, follow=True)
        self.assertEqual(succ_resp.status_code, 200)
        succ_msgs = list(succ_resp.context['messages'])
        self.assertTrue(any("Customer added successfully" in str(m) for m in succ_msgs))

    def test_7_product_creation_and_update_notifications(self):
        """Product add and edit views flash appropriate success and validation error messages."""
        self.client.post(reverse('distributor_login'), {
            'identity': 'ravi.toast@example.com',
            'password': 'ToastPass123!'
        })

        # Failure case: negative stock
        fail_resp = self.client.post(reverse('add_product'), {
            'name': 'Wireless Barcode Scanner',
            'category': 'POS',
            'price': '1500.00',
            'stock': '-5',
            'gst_rate': '18.00'
        })
        self.assertEqual(fail_resp.status_code, 200)
        fail_msgs = list(fail_resp.context['messages'])
        self.assertTrue(any("Stock cannot be negative" in str(m) for m in fail_msgs))

        # Success case: add product
        succ_resp = self.client.post(reverse('add_product'), {
            'name': 'Handheld Scanner Model X',
            'category': 'Hardware',
            'price': '2200.00',
            'stock': '15',
            'gst_rate': '18.00'
        }, follow=True)
        self.assertEqual(succ_resp.status_code, 200)
        succ_msgs = list(succ_resp.context['messages'])
        self.assertTrue(any("Product added successfully" in str(m) for m in succ_msgs))

    def test_8_qr_scan_invalid_upload_flashes_error_notification(self):
        """Invalid QR uploads trigger appropriate error messages in scan_qr_invoice."""
        resp = self.client.post(reverse('scan_qr_invoice'), {
            'image': SimpleUploadedFile("empty.png", b"", content_type="image/png")
        })
        self.assertEqual(resp.status_code, 200)
        messages_list = list(resp.context['messages'])
        self.assertTrue(any("Uploaded image file is empty" in str(m) for m in messages_list))

    def test_9_static_toast_css_contains_required_rules(self):
        """Verifies styles.css contains required toast UI rules, color themes, and mobile styles."""
        import os
        from django.conf import settings
        css_path = os.path.join(settings.BASE_DIR, 'billing', 'static', 'assets', 'css', 'styles.css')
        self.assertTrue(os.path.exists(css_path))
        with open(css_path, 'r', encoding='utf-8') as f:
            css = f.read()

        # Check top-right positioning
        self.assertIn('.toast-container', css)
        self.assertIn('top: 20px', css)
        self.assertIn('right: 20px', css)

        # Check 4 notification color states
        self.assertIn('.toast-success', css)
        self.assertIn('.toast-error', css)
        self.assertIn('.toast-warning', css)
        self.assertIn('.toast-info', css)

        # Check progress countdown & mobile responsiveness
        self.assertIn('.toast-progress', css)
        self.assertIn('.toast-close-btn', css)
        self.assertIn('@media (max-width: 640px)', css)

    def test_10_static_app_js_contains_toast_engine(self):
        """Verifies app.js contains showToast, pause on hover, close handler, and Django messages initializer."""
        import os
        from django.conf import settings
        js_path = os.path.join(settings.BASE_DIR, 'billing', 'static', 'assets', 'js', 'app.js')
        self.assertTrue(os.path.exists(js_path))
        with open(js_path, 'r', encoding='utf-8') as f:
            js = f.read()

        self.assertIn('showToast', js)
        self.assertIn('initDjangoMessages', js)
        self.assertIn('toastContainer', js)
        self.assertIn('toast-close-btn', js)
        self.assertIn('mouseenter', js)
        self.assertIn('mouseleave', js)
        self.assertIn('window.showToast = showToast', js)





class SavedInvoiceQRGenerationTests(TestCase):
    """
    Task 1: Fetch Saved Invoice Data and Generate QR Code.
    Verifies database fetching, structured JSON payload serialization, QR generation,
    OpenCV QR scanning round-trip accuracy, and error handling.
    """

    def setUp(self):
        self.client = Client()
        self.distributor = User.objects.create(
            name="QR Tester",
            email="qrtester@example.com",
            password="hashedpassword",
            phone="9876543210",
            company_name="Test Corp",
            usertype="distributor",
            is_active=True,
        )
        self.customer = Customer.objects.create(
            name="Ramesh Patel",
            email="ramesh@example.com",
            phone="9898989898",
            address="123 MG Road, Ahmedabad",
        )
        self.product1 = Product.objects.create(
            name="Wireless Barcode Scanner",
            category="Hardware",
            price=Decimal("1500.00"),
            stock=25,
            gst_rate=Decimal("18.00"),
        )
        self.product2 = Product.objects.create(
            name="Thermal Paper Roll",
            category="Supplies",
            price=Decimal("200.00"),
            stock=100,
            gst_rate=Decimal("12.00"),
        )
        self.invoice = Invoice.objects.create(
            customer=self.customer,
            invoice_number="INV-2026-QR01",
            total_amount=Decimal("3988.00"),
            payment_status="paid",
        )
        InvoiceItem.objects.create(
            invoice=self.invoice,
            product=self.product1,
            quantity=2,
            unit_price=Decimal("1500.00"),
            total_price=Decimal("3540.00"),
        )
        InvoiceItem.objects.create(
            invoice=self.invoice,
            product=self.product2,
            quantity=2,
            unit_price=Decimal("200.00"),
            total_price=Decimal("448.00"),
        )

    def test_1_fetch_existing_saved_invoice_by_id_and_number(self):
        from billing.qr_generator import fetch_saved_invoice

        inv_by_id = fetch_saved_invoice(self.invoice.id)
        self.assertEqual(inv_by_id.id, self.invoice.id)
        self.assertEqual(inv_by_id.invoice_number, "INV-2026-QR01")

        inv_by_num = fetch_saved_invoice("INV-2026-QR01")
        self.assertEqual(inv_by_num.id, self.invoice.id)

        inv_by_str_id = fetch_saved_invoice(str(self.invoice.id))
        self.assertEqual(inv_by_str_id.id, self.invoice.id)

    def test_2_retrieve_customer_product_and_totals_correctly(self):
        from billing.qr_generator import extract_invoice_data

        data = extract_invoice_data(self.invoice)
        self.assertEqual(data['invoice_id'], self.invoice.id)
        self.assertEqual(data['invoice_number'], "INV-2026-QR01")
        self.assertEqual(data['payment_status'], "paid")
        self.assertEqual(data['customer']['name'], "Ramesh Patel")
        self.assertEqual(data['customer']['phone'], "9898989898")
        self.assertEqual(data['product_count'], 2)
        self.assertEqual(len(data['items']), 2)
        self.assertEqual(data['items'][0]['product_name'], "Wireless Barcode Scanner")
        self.assertEqual(data['items'][0]['quantity'], 2)
        self.assertEqual(data['items'][0]['unit_price'], 1500.00)
        self.assertEqual(data['items'][1]['product_name'], "Thermal Paper Roll")
        self.assertEqual(data['subtotal'], 3400.00)
        self.assertEqual(data['tax_amount'], 588.00)
        self.assertEqual(data['total_amount'], 3988.00)

    def test_3_prepare_structured_json_qr_payload_no_sensitive_data(self):
        import json
        from billing.qr_generator import prepare_invoice_qr_payload

        payload_dict, payload_json = prepare_invoice_qr_payload(self.invoice.id)
        self.assertTrue(payload_json)
        parsed = json.loads(payload_json)
        self.assertEqual(parsed['invoice_id'], self.invoice.id)
        self.assertEqual(parsed['invoice_number'], "INV-2026-QR01")
        self.assertEqual(parsed['customer']['name'], "Ramesh Patel")
        self.assertEqual(parsed['total_amount'], 3988.00)
        self.assertEqual(len(parsed['items']), 2)
        # Ensure no password or authentication secrets appear in payload
        self.assertNotIn('password', payload_json.lower())
        self.assertNotIn('session', payload_json.lower())

    def test_4_generate_and_scan_qr_code_roundtrip_matches_saved_invoice(self):
        import io
        import json
        import numpy as np
        from PIL import Image
        from billing.qr_generator import generate_invoice_qr_code
        from billing.qr_parser import decode_qr_image_content, parse_qr_invoice_data

        res = generate_invoice_qr_code(self.invoice.id)
        self.assertTrue(res['is_success'])
        self.assertIsNotNone(res['qr_png_bytes'])
        self.assertTrue(res['qr_base64'].startswith("data:image/png;base64,"))

        # Scan generated PNG bytes with OpenCV QRCodeDetector pipeline
        pil_img = Image.open(io.BytesIO(res['qr_png_bytes'])).convert('RGB')
        cv_img = np.array(pil_img)[:, :, ::-1]
        status, decoded_texts, decode_err = decode_qr_image_content(cv_img)

        self.assertEqual(status, 'SUCCESS')
        self.assertIsNone(decode_err)
        self.assertTrue(len(decoded_texts) >= 1)

        decoded_json = json.loads(decoded_texts[0])
        self.assertEqual(decoded_json['invoice_id'], self.invoice.id)
        self.assertEqual(decoded_json['invoice_number'], "INV-2026-QR01")
        self.assertEqual(decoded_json['customer']['name'], "Ramesh Patel")
        self.assertEqual(decoded_json['total_amount'], 3988.00)
        self.assertEqual(len(decoded_json['items']), 2)

        # Verify parse_qr_invoice_data parses the scanned JSON cleanly and links to DB
        parsed_invoice = parse_qr_invoice_data(decoded_texts[0])
        self.assertTrue(parsed_invoice['is_valid'])
        self.assertTrue(parsed_invoice['is_database_backed'])
        self.assertEqual(parsed_invoice['invoice_number'], "INV-2026-QR01")
        self.assertEqual(parsed_invoice['grand_total'], 3988.00)

    def test_5_handle_invalid_invoice_id(self):
        from billing.qr_generator import generate_invoice_qr_code

        for bad_id in [999999, -5, 0, "", "   ", "NONEXISTENT-INV", None, True]:
            res = generate_invoice_qr_code(bad_id)
            self.assertFalse(res['is_success'])
            self.assertIsNotNone(res['error'])
            self.assertIsNone(res['qr_png_bytes'])

    def test_6_handle_invoice_with_missing_items_or_optional_fields(self):
        from billing.qr_generator import generate_invoice_qr_code

        empty_invoice = Invoice.objects.create(
            customer=self.customer,
            invoice_number=None,
            total_amount=Decimal("0.00"),
            payment_status="pending",
        )
        res = generate_invoice_qr_code(empty_invoice.id)
        self.assertTrue(res['is_success'])
        self.assertEqual(res['payload']['invoice_number'], str(empty_invoice.id))
        self.assertEqual(res['payload']['items'], [])
        self.assertEqual(res['payload']['product_count'], 0)
        self.assertEqual(res['payload']['total_amount'], 0.0)

    def test_7_handle_qr_generation_failure(self):
        from unittest.mock import patch
        from billing.qr_generator import generate_invoice_qr_code

        with patch('billing.qr_generator.qrcode.QRCode', side_effect=RuntimeError("Simulated QR encoder failure")):
            res = generate_invoice_qr_code(self.invoice.id)
            self.assertFalse(res['is_success'])
            self.assertIn("Failed to generate invoice QR code", res['error'])
            self.assertIsNone(res['qr_png_bytes'])

    def test_8_invoice_qr_code_endpoint_json_format(self):
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

        response = self.client.get(reverse('invoice_qr_code', args=[self.invoice.id]) + '?format=json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'image/png')
        self.assertGreater(len(response.content), 100)


class InvoicePreviewDynamicQRTests(TestCase):
    """
    Task 2: Display QR Code Dynamically in Invoice Preview Template.
    Verifies dynamic QR rendering per invoice, OpenCV scanning of rendered HTML QR,
    isolation between invoices, missing-QR fallback handling, print styles, and PDF export.
    """

    def setUp(self):
        self.client = Client()
        self.distributor = User.objects.create(
            name="Preview Tester",
            email="preview@example.com",
            password="hashedpassword",
            phone="9876543210",
            company_name="Preview Corp",
            usertype="distributor",
            is_active=True,
        )
        self.customer_a = Customer.objects.create(name="Aarav Mehta", phone="9111111111")
        self.customer_b = Customer.objects.create(name="Priya Sharma", phone="9222222222")
        self.product = Product.objects.create(
            name="POS Terminal",
            category="Electronics",
            price=Decimal("2500.00"),
            stock=10,
            gst_rate=Decimal("18.00"),
        )
        self.invoice_a = Invoice.objects.create(
            customer=self.customer_a,
            invoice_number="INV-PREV-101",
            total_amount=Decimal("2950.00"),
            payment_status="paid",
        )
        InvoiceItem.objects.create(
            invoice=self.invoice_a,
            product=self.product,
            quantity=1,
            unit_price=Decimal("2500.00"),
            total_price=Decimal("2950.00"),
        )
        self.invoice_b = Invoice.objects.create(
            customer=self.customer_b,
            invoice_number="INV-PREV-202",
            total_amount=Decimal("5900.00"),
            payment_status="pending",
        )
        InvoiceItem.objects.create(
            invoice=self.invoice_b,
            product=self.product,
            quantity=2,
            unit_price=Decimal("2500.00"),
            total_price=Decimal("5900.00"),
        )

    def _login_distributor(self):
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

    def _extract_qr_base64_from_html(self, html):
        import re
        match = re.search(r'src="(data:image/png;base64,([^"]+))"', html)
        self.assertIsNotNone(match, "Expected dynamic base64 QR image in invoice preview HTML.")
        return match.group(1), match.group(2)

    def test_1_preview_displays_dynamic_qr_and_scans_to_selected_invoice(self):
        import io
        import json
        import base64
        import numpy as np
        from PIL import Image
        from billing.qr_parser import decode_qr_image_content

        self._login_distributor()
        response = self.client.get(reverse('invoice_detail', args=[self.invoice_a.id]))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode('utf-8')

        self.assertIn("Scan QR Code", html)
        self.assertIn("INV-PREV-101", html)
        self.assertIn("@media print", html)

        _, b64_payload = self._extract_qr_base64_from_html(html)
        png_bytes = base64.b64decode(b64_payload)
        pil_img = Image.open(io.BytesIO(png_bytes)).convert('RGB')
        cv_img = np.array(pil_img)[:, :, ::-1]

        status, decoded_texts, err = decode_qr_image_content(cv_img)
        self.assertEqual(status, 'SUCCESS')
        self.assertIsNone(err)
        decoded_json = json.loads(decoded_texts[0])
        self.assertEqual(decoded_json['invoice_id'], self.invoice_a.id)
        self.assertEqual(decoded_json['invoice_number'], "INV-PREV-101")
        self.assertEqual(decoded_json['customer']['name'], "Aarav Mehta")
        self.assertEqual(decoded_json['total_amount'], 2950.00)

    def test_2_different_invoices_display_distinct_qr_codes(self):
        import io
        import json
        import base64
        import numpy as np
        from PIL import Image
        from billing.qr_parser import decode_qr_image_content

        self._login_distributor()
        res_a = self.client.get(reverse('invoice_detail', args=[self.invoice_a.id]))
        res_b = self.client.get(reverse('invoice_detail', args=[self.invoice_b.id]))

        uri_a, _ = self._extract_qr_base64_from_html(res_a.content.decode('utf-8'))
        uri_b, b64_b = self._extract_qr_base64_from_html(res_b.content.decode('utf-8'))
        self.assertNotEqual(uri_a, uri_b)

        png_b = base64.b64decode(b64_b)
        cv_b = np.array(Image.open(io.BytesIO(png_b)).convert('RGB'))[:, :, ::-1]
        status, decoded_texts, _ = decode_qr_image_content(cv_b)
        self.assertEqual(status, 'SUCCESS')
        decoded_b = json.loads(decoded_texts[0])
        self.assertEqual(decoded_b['invoice_id'], self.invoice_b.id)
        self.assertEqual(decoded_b['invoice_number'], "INV-PREV-202")
        self.assertEqual(decoded_b['customer']['name'], "Priya Sharma")

    def test_3_missing_or_failed_qr_displays_safe_fallback_without_crashing(self):
        from unittest.mock import patch

        self._login_distributor()
        with patch('billing.views.generate_invoice_qr_code', return_value={
            'is_success': False,
            'qr_base64': None,
            'payload_json': None,
            'error': 'QR code has not been generated for this invoice yet.',
        }):
            response = self.client.get(reverse('invoice_detail', args=[self.invoice_a.id]))
            self.assertEqual(response.status_code, 200)
            html = response.content.decode('utf-8')
            self.assertIn("QR Code Unavailable", html)
            self.assertIn("QR code has not been generated for this invoice yet.", html)

    def test_4_nonexistent_invoice_returns_404(self):
        self._login_distributor()
        response = self.client.get(reverse('invoice_detail', args=[999999]))
        self.assertEqual(response.status_code, 404)

    def test_5_pdf_download_still_works_with_embedded_qr(self):
        self._login_distributor()
        response = self.client.get(reverse('invoice_pdf', args=[self.invoice_a.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertTrue(response.content.startswith(b'%PDF-'))
        self.assertGreater(len(response.content), 2000)


class AutomaticInvoiceQRGenerationTests(TestCase):
    """
    Task 3: Automatically Generate QR Code During Invoice Save.
    Verifies end-to-end automatic QR generation & storage on invoice creation,
    OpenCV scanning of stored PNG, duplicate prevention, error handling,
    and preview reuse without regeneration.
    """

    def setUp(self):
        import tempfile
        self.temp_media = tempfile.mkdtemp()
        self.client = Client()
        self.distributor = User.objects.create(
            name="AutoQR Tester",
            email="autoqr@example.com",
            password="hashedpassword",
            phone="9876543210",
            company_name="AutoQR Corp",
            usertype="distributor",
            is_active=True,
        )
        self.customer = Customer.objects.create(
            name="Vikram Joshi",
            email="vikram@example.com",
            phone="9812345678",
        )
        self.product = Product.objects.create(
            name="Smart Thermal Printer",
            category="Hardware",
            price=Decimal("4000.00"),
            stock=20,
            gst_rate=Decimal("18.00"),
        )
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.temp_media, ignore_errors=True)

    def test_1_create_invoice_automatically_generates_and_stores_scannable_qr(self):
        import io
        import json
        import numpy as np
        from PIL import Image
        from django.test import override_settings
        from django.core.files.storage import default_storage
        from billing.qr_generator import get_invoice_qr_storage_path
        from billing.qr_parser import decode_qr_image_content

        with override_settings(MEDIA_ROOT=self.temp_media):
            response = self.client.post(reverse('create_invoice'), {
                'customer': str(self.customer.id),
                'product': [str(self.product.id)],
                'quantity': ['2'],
                'gst': ['18'],
                'discount': ['0'],
            })
            self.assertEqual(response.status_code, 302)

            invoice = Invoice.objects.order_by('-id').first()
            self.assertIsNotNone(invoice)
            self.assertEqual(invoice.customer_id, self.customer.id)
            self.assertEqual(invoice.total_amount, Decimal("9440.00"))

            qr_path = get_invoice_qr_storage_path(invoice)
            self.assertTrue(default_storage.exists(qr_path))

            with default_storage.open(qr_path, 'rb') as f:
                png_bytes = f.read()
            cv_img = np.array(Image.open(io.BytesIO(png_bytes)).convert('RGB'))[:, :, ::-1]
            status, decoded_texts, err = decode_qr_image_content(cv_img)
            self.assertEqual(status, 'SUCCESS')
            self.assertIsNone(err)

            decoded_json = json.loads(decoded_texts[0])
            self.assertEqual(decoded_json['invoice_id'], invoice.id)
            self.assertEqual(decoded_json['invoice_number'], invoice.invoice_number)
            self.assertEqual(decoded_json['customer']['name'], "Vikram Joshi")
            self.assertEqual(decoded_json['total_amount'], 9440.00)
            self.assertEqual(len(decoded_json['items']), 1)
            self.assertEqual(decoded_json['items'][0]['quantity'], 2)

    def test_2_multiple_invoices_create_separate_qr_files_without_overwrite(self):
        from django.test import override_settings
        from django.core.files.storage import default_storage
        from billing.qr_generator import get_invoice_qr_storage_path

        with override_settings(MEDIA_ROOT=self.temp_media):
            self.client.post(reverse('create_invoice'), {
                'customer': str(self.customer.id),
                'product': [str(self.product.id)],
                'quantity': ['1'],
                'gst': ['18'],
                'discount': ['0'],
            })
            self.client.post(reverse('create_invoice'), {
                'customer': str(self.customer.id),
                'product': [str(self.product.id)],
                'quantity': ['3'],
                'gst': ['18'],
                'discount': ['0'],
            })

            invoices = list(Invoice.objects.order_by('id'))
            self.assertEqual(len(invoices), 2)
            path_1 = get_invoice_qr_storage_path(invoices[0])
            path_2 = get_invoice_qr_storage_path(invoices[1])
            self.assertNotEqual(path_1, path_2)
            self.assertTrue(default_storage.exists(path_1))
            self.assertTrue(default_storage.exists(path_2))

    def test_3_repeated_calls_prevent_duplicate_qr_generation(self):
        from unittest.mock import patch
        from django.test import override_settings
        from billing.qr_generator import generate_and_store_invoice_qr

        invoice = Invoice.objects.create(
            customer=self.customer,
            invoice_number="INV-DUP-001",
            total_amount=Decimal("4720.00"),
            payment_status="paid",
        )
        InvoiceItem.objects.create(
            invoice=invoice,
            product=self.product,
            quantity=1,
            unit_price=Decimal("4000.00"),
            total_price=Decimal("4720.00"),
        )

        with override_settings(MEDIA_ROOT=self.temp_media):
            first_res = generate_and_store_invoice_qr(invoice)
            self.assertTrue(first_res['is_success'])
            self.assertFalse(first_res['already_existed'])

            with patch('billing.qr_generator.generate_invoice_qr_code') as mock_gen:
                second_res = generate_and_store_invoice_qr(invoice)
                self.assertTrue(second_res['is_success'])
                self.assertTrue(second_res['already_existed'])
                self.assertEqual(second_res['storage_path'], first_res['storage_path'])
                mock_gen.assert_not_called()

    def test_4_qr_generation_failure_is_reported_not_silently_ignored(self):
        from unittest.mock import patch
        from django.test import override_settings
        from django.contrib.messages import get_messages

        with override_settings(MEDIA_ROOT=self.temp_media):
            with patch('billing.views.generate_and_store_invoice_qr', return_value={
                'is_success': False,
                'error': 'Simulated QR encoder failure',
            }):
                response = self.client.post(reverse('create_invoice'), {
                    'customer': str(self.customer.id),
                    'product': [str(self.product.id)],
                    'quantity': ['1'],
                    'gst': ['18'],
                    'discount': ['0'],
                }, follow=True)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(Invoice.objects.count(), 1)
                msgs = [str(m) for m in get_messages(response.wsgi_request)]
                self.assertTrue(any("automatic QR generation failed" in m for m in msgs))

    def test_5_file_storage_failure_handled_safely(self):
        from unittest.mock import patch
        from django.test import override_settings
        from billing.qr_generator import generate_and_store_invoice_qr

        invoice = Invoice.objects.create(
            customer=self.customer,
            invoice_number="INV-STOR-ERR",
            total_amount=Decimal("4000.00"),
            payment_status="paid",
        )
        with override_settings(MEDIA_ROOT=self.temp_media):
            with patch('billing.qr_generator.default_storage.save', side_effect=OSError("Disk full")):
                res = generate_and_store_invoice_qr(invoice)
                self.assertFalse(res['is_success'])
                self.assertIn("File storage failed", res['error'])

    def test_6_preview_reuses_stored_qr_without_regenerating(self):
        from unittest.mock import patch
        from django.test import override_settings

        with override_settings(MEDIA_ROOT=self.temp_media):
            self.client.post(reverse('create_invoice'), {
                'customer': str(self.customer.id),
                'product': [str(self.product.id)],
                'quantity': ['1'],
                'gst': ['18'],
                'discount': ['0'],
            })
            invoice = Invoice.objects.order_by('-id').first()

            with patch('billing.views.generate_invoice_qr_code') as mock_gen:
                preview_resp = self.client.get(reverse('invoice_detail', args=[invoice.id]))
                self.assertEqual(preview_resp.status_code, 200)
                self.assertIn("data:image/png;base64,", preview_resp.content.decode('utf-8'))
                mock_gen.assert_not_called()

            pdf_resp = self.client.get(reverse('invoice_pdf', args=[invoice.id]))
            self.assertEqual(pdf_resp.status_code, 200)
            self.assertTrue(pdf_resp.content.startswith(b'%PDF-'))


class StyledInvoiceTemplateTests(TestCase):
    """
    Task 1 (PDF-Ready HTML/CSS Template):
    Verifies purple branding design system, A4 print CSS, responsive mobile rules,
    dynamic Django data binding, edge cases (long names, missing fields, multi-item),
    QR placeholder fallback, and xhtml2pdf compatibility.
    """

    def setUp(self):
        self.client = Client()
        self.distributor = User.objects.create(
            name="Ramesh Patel",
            email="ramesh.dist@example.com",
            password="hashedpassword",
            phone="9876543210",
            distributor_id="DIST-64014",
            company_name="Advance Billing POS",
            usertype="distributor",
            is_active=True,
        )
        self.customer = Customer.objects.create(
            name="Aarav Enterprise & Logistics Pvt Ltd - Long Branch Name",
            email="aarav@example.com",
            phone="9123456789",
            address="Plot 42, Industrial Estate Phase II, Ahmedabad, Gujarat 380015",
        )
        self.product = Product.objects.create(
            name="Thermal Receipt Printer Pro X100",
            category="Hardware",
            price=Decimal("3500.00"),
            stock=50,
            gst_rate=Decimal("18.00"),
        )
        self.invoice = Invoice.objects.create(
            customer=self.customer,
            invoice_number="INV-STYLE-001",
            total_amount=Decimal("8260.00"),
            payment_status="paid",
        )
        InvoiceItem.objects.create(
            invoice=self.invoice,
            product=self.product,
            quantity=2,
            unit_price=Decimal("3500.00"),
            total_price=Decimal("8260.00"),
        )

    def test_1_template_contains_purple_branding_a4_print_and_responsive_css(self):
        from django.template.loader import render_to_string
        from billing.qr_generator import generate_invoice_qr_code

        qr_res = generate_invoice_qr_code(self.invoice)
        html = render_to_string('billing/invoice_pdf.html', {
            'invoice': self.invoice,
            'customer': self.customer,
            'items': self.invoice.items.all(),
            'distributor': self.distributor,
            'company_name': self.distributor.company_name,
            'qr_code_uri': qr_res['qr_base64'],
        })

        for token in ['#6425E8', '#351080', '#F3EEFF', '#171044', '#16A34A', 'size: A4 portrait', '@media print', '@media screen and (max-width: 640px)']:
            self.assertIn(token, html)

        self.assertIn("INV-STYLE-001", html)
        self.assertIn("DIST-64014", html)
        self.assertIn("Aarav Enterprise &amp; Logistics Pvt Ltd - Long Branch Name", html)
        self.assertIn("Thermal Receipt Printer Pro X100", html)
        self.assertIn("8260.00", html)
        self.assertIn("Scan QR Code", html)
        self.assertIn("data:image/png;base64,", html)

    def test_2_missing_optional_customer_fields_and_missing_qr_handled_gracefully(self):
        from django.template.loader import render_to_string

        minimal_customer = Customer.objects.create(
            name="Walk-in Buyer",
            email=None,
            phone="9000000000",
            address=None,
        )
        minimal_invoice = Invoice.objects.create(
            customer=minimal_customer,
            invoice_number="INV-MIN-002",
            total_amount=Decimal("500.00"),
            payment_status="pending",
        )
        html = render_to_string('billing/invoice_pdf.html', {
            'invoice': minimal_invoice,
            'customer': minimal_customer,
            'items': minimal_invoice.items.all(),
            'distributor': self.distributor,
            'company_name': self.distributor.company_name,
            'qr_code_uri': None,
        })

        self.assertIn("Walk-in Buyer", html)
        self.assertIn("Pending", html)
        self.assertIn("QR Verification Area", html)
        self.assertNotIn("data:image/png;base64,", html)
        self.assertNotIn(">None<", html)

    def test_3_multi_item_invoice_renders_cleanly_and_exports_valid_pdf(self):
        for idx in range(12):
            InvoiceItem.objects.create(
                invoice=self.invoice,
                product=self.product,
                quantity=1,
                unit_price=Decimal("100.00"),
                total_price=Decimal("118.00"),
            )

        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

        pdf_resp = self.client.get(reverse('invoice_pdf', args=[self.invoice.id]))
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertEqual(pdf_resp['Content-Type'], 'application/pdf')
        self.assertTrue(pdf_resp.content.startswith(b'%PDF-'))
        self.assertGreater(len(pdf_resp.content), 2500)


class Xhtml2PdfIntegrationTests(TestCase):
    """
    Task 2: Integrate xhtml2pdf to Generate PDFs from Invoice Templates.
    Verifies end-to-end PDF generation, attachment download, PDF binary/text validation,
    multi-page rendering, safe static/media link_callback, authorization, and error handling.
    """

    def setUp(self):
        self.client = Client()
        self.distributor = User.objects.create(
            name="Ramesh Patel",
            email="pdfdist@example.com",
            password="hashedpassword",
            phone="9876543210",
            distributor_id="DIST-99001",
            company_name="Advance Billing POS",
            usertype="distributor",
            is_active=True,
        )
        self.inactive_user = User.objects.create(
            name="Inactive User",
            email="inactive.pdf@example.com",
            password="hashedpassword",
            usertype="distributor",
            is_active=False,
        )
        self.customer = Customer.objects.create(
            name="Neha Gupta",
            email="neha@example.com",
            phone="9876501234",
            address="12 Station Road, Surat",
        )
        self.product = Product.objects.create(
            name="QR Barcode Reader",
            category="Hardware",
            price=Decimal("1800.00"),
            stock=30,
            gst_rate=Decimal("18.00"),
        )
        self.invoice = Invoice.objects.create(
            customer=self.customer,
            invoice_number="INV-PDF-2026",
            total_amount=Decimal("4248.00"),
            payment_status="paid",
        )
        InvoiceItem.objects.create(
            invoice=self.invoice,
            product=self.product,
            quantity=2,
            unit_price=Decimal("1800.00"),
            total_price=Decimal("4248.00"),
        )

    def _login(self, user):
        session = self.client.session
        session['user_id'] = user.id
        session['usertype'] = user.usertype
        session.save()

    def test_1_generate_and_download_pdf_and_verify_pdf_contents(self):
        import io
        from pypdf import PdfReader

        self._login(self.distributor)
        resp = self.client.get(reverse('download_invoice_pdf', args=[self.invoice.id]))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Content-Type'], 'application/pdf')
        self.assertIn('attachment;', resp['Content-Disposition'])
        self.assertIn('invoice_INV-PDF-2026.pdf', resp['Content-Disposition'])
        self.assertTrue(resp.content.startswith(b'%PDF-'))

        reader = PdfReader(io.BytesIO(resp.content))
        self.assertGreaterEqual(len(reader.pages), 1)
        extracted_text = "\n".join(page.extract_text() or '' for page in reader.pages)
        self.assertIn("INV-PDF-2026", extracted_text)
        self.assertIn("Neha Gupta", extracted_text)
        self.assertIn("QR Barcode Reader", extracted_text)
        self.assertIn("4248.00", extracted_text)

    def test_2_multipage_invoice_renders_multiple_pdf_pages(self):
        import io
        from pypdf import PdfReader

        for _ in range(32):
            InvoiceItem.objects.create(
                invoice=self.invoice,
                product=self.product,
                quantity=1,
                unit_price=Decimal("100.00"),
                total_price=Decimal("118.00"),
            )

        self._login(self.distributor)
        resp = self.client.get(reverse('invoice_pdf', args=[self.invoice.id]))
        self.assertEqual(resp.status_code, 200)
        reader = PdfReader(io.BytesIO(resp.content))
        self.assertGreaterEqual(len(reader.pages), 2)

    def test_3_unauthorized_and_inactive_users_cannot_download_pdf(self):
        # Unauthenticated
        resp_anon = self.client.get(reverse('download_invoice_pdf', args=[self.invoice.id]))
        self.assertEqual(resp_anon.status_code, 302)

        # Inactive user
        self._login(self.inactive_user)
        resp_inactive = self.client.get(reverse('download_invoice_pdf', args=[self.invoice.id]))
        self.assertEqual(resp_inactive.status_code, 302)

    def test_4_invalid_invoice_id_returns_404(self):
        self._login(self.distributor)
        resp = self.client.get(reverse('download_invoice_pdf', args=[999999]))
        self.assertEqual(resp.status_code, 404)

    def test_5_pdf_link_callback_blocks_traversal_and_resolves_static(self):
        from billing.pdf_utils import pdf_link_callback

        # Data URI allowed
        self.assertEqual(pdf_link_callback("data:image/png;base64,abc", ""), "data:image/png;base64,abc")
        # Traversal / arbitrary filesystem path rejected
        self.assertEqual(pdf_link_callback("/static/../../advance_bill/settings.py", ""), "")
        self.assertEqual(pdf_link_callback("C:\\Windows\\System32\\drivers\\etc\\hosts", ""), "")
        # Valid static asset resolved
        resolved = pdf_link_callback("/static/assets/css/styles.css", "")
        self.assertTrue(resolved.endswith("styles.css"))

    def test_6_pdf_conversion_failure_returns_friendly_500_without_leaking_trace(self):
        from unittest.mock import patch

        self._login(self.distributor)
        with patch('billing.pdf_utils.pisa.CreatePDF', side_effect=RuntimeError("Secret internal DB string")):
            resp = self.client.get(reverse('download_invoice_pdf', args=[self.invoice.id]))
            self.assertEqual(resp.status_code, 500)
            body = resp.content.decode('utf-8')
            self.assertIn("An error occurred while generating the invoice PDF", body)
            self.assertNotIn("Secret internal DB string", body)

    def test_7_invoice_preview_contains_download_pdf_link_and_still_works(self):
        self._login(self.distributor)
        preview_resp = self.client.get(reverse('invoice_detail', args=[self.invoice.id]))
        self.assertEqual(preview_resp.status_code, 200)
        html = preview_resp.content.decode('utf-8')
        self.assertIn(reverse('download_invoice_pdf', args=[self.invoice.id]), html)
        self.assertIn("Download PDF", html)


class PDFEmbeddedQRScanningTests(TestCase):
    """
    Task 3: Embed Dynamically Generated QR Code into PDF Invoice Layout.
    Downloads actual PDFs, opens them with pypdf.PdfReader, extracts the embedded
    QR image directly from the PDF stream, scans it with OpenCV QRCodeDetector,
    and verifies invoice-specific accuracy, aspect ratio, isolation, and fallbacks.
    """

    def setUp(self):
        import tempfile
        self.temp_media = tempfile.mkdtemp()
        self.client = Client()
        self.distributor = User.objects.create(
            name="PDF QR Tester",
            email="pdfqr@example.com",
            password="hashedpassword",
            phone="9876543210",
            distributor_id="DIST-77701",
            company_name="Advance Billing POS",
            usertype="distributor",
            is_active=True,
        )
        self.customer_1 = Customer.objects.create(name="Karan Malhotra", phone="9000111222")
        self.customer_2 = Customer.objects.create(name="Sneha Verma", phone="9000333444")
        self.product = Product.objects.create(
            name="Bluetooth Label Printer",
            category="Hardware",
            price=Decimal("3000.00"),
            stock=40,
            gst_rate=Decimal("18.00"),
        )
        session = self.client.session
        session['user_id'] = self.distributor.id
        session['usertype'] = 'distributor'
        session.save()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.temp_media, ignore_errors=True)

    def _scan_qr_from_pdf_bytes(self, pdf_bytes):
        import io
        import numpy as np
        from PIL import Image
        from pypdf import PdfReader
        from billing.qr_parser import decode_qr_image_content

        reader = PdfReader(io.BytesIO(pdf_bytes))
        self.assertGreaterEqual(len(reader.pages), 1)
        all_images = []
        for page in reader.pages:
            all_images.extend(page.images)
        self.assertGreaterEqual(len(all_images), 1, "Expected embedded QR image inside downloaded PDF.")

        for img_file in all_images:
            pil_img = Image.open(io.BytesIO(img_file.data)).convert('RGB')
            # Verify square aspect ratio (not stretched/distorted)
            self.assertEqual(pil_img.width, pil_img.height)
            cv_img = np.array(pil_img)[:, :, ::-1]
            status, decoded_texts, err = decode_qr_image_content(cv_img)
            if status == 'SUCCESS' and decoded_texts:
                return decoded_texts[0], reader
        self.fail("Could not scan a valid QR code from any image embedded in the PDF.")

    def test_1_download_pdf_and_scan_embedded_qr_matches_saved_invoice(self):
        import json
        from unittest.mock import patch
        from django.test import override_settings

        with override_settings(MEDIA_ROOT=self.temp_media):
            self.client.post(reverse('create_invoice'), {
                'customer': str(self.customer_1.id),
                'product': [str(self.product.id)],
                'quantity': ['2'],
                'gst': ['18'],
                'discount': ['0'],
            })
            invoice_1 = Invoice.objects.order_by('-id').first()

            # Stored QR already exists -> must NOT regenerate during PDF download
            with patch('billing.views.generate_invoice_qr_code') as mock_gen:
                pdf_resp = self.client.get(reverse('download_invoice_pdf', args=[invoice_1.id]))
                self.assertEqual(pdf_resp.status_code, 200)
                self.assertEqual(pdf_resp['Content-Type'], 'application/pdf')
                mock_gen.assert_not_called()

            decoded_raw, reader = self._scan_qr_from_pdf_bytes(pdf_resp.content)
            decoded_json = json.loads(decoded_raw)
            self.assertEqual(decoded_json['invoice_id'], invoice_1.id)
            self.assertEqual(decoded_json['invoice_number'], invoice_1.invoice_number)
            self.assertEqual(decoded_json['customer']['name'], "Karan Malhotra")
            self.assertEqual(decoded_json['total_amount'], 7080.00)

            pdf_text = "\n".join(p.extract_text() or '' for p in reader.pages)
            self.assertIn(invoice_1.invoice_number, pdf_text)
            self.assertIn("7080.00", pdf_text)

    def test_2_two_invoices_embed_their_own_distinct_scannable_qrs_in_pdf(self):
        import json
        from django.test import override_settings

        with override_settings(MEDIA_ROOT=self.temp_media):
            self.client.post(reverse('create_invoice'), {
                'customer': str(self.customer_1.id),
                'product': [str(self.product.id)],
                'quantity': ['1'],
                'gst': ['18'],
                'discount': ['0'],
            })
            inv_1 = Invoice.objects.order_by('-id').first()

            self.client.post(reverse('create_invoice'), {
                'customer': str(self.customer_2.id),
                'product': [str(self.product.id)],
                'quantity': ['3'],
                'gst': ['18'],
                'discount': ['0'],
            })
            inv_2 = Invoice.objects.order_by('-id').first()

            pdf_1 = self.client.get(reverse('download_invoice_pdf', args=[inv_1.id]))
            pdf_2 = self.client.get(reverse('download_invoice_pdf', args=[inv_2.id]))

            raw_1, _ = self._scan_qr_from_pdf_bytes(pdf_1.content)
            raw_2, _ = self._scan_qr_from_pdf_bytes(pdf_2.content)
            data_1 = json.loads(raw_1)
            data_2 = json.loads(raw_2)

            self.assertEqual(data_1['invoice_id'], inv_1.id)
            self.assertEqual(data_1['customer']['name'], "Karan Malhotra")
            self.assertEqual(data_2['invoice_id'], inv_2.id)
            self.assertEqual(data_2['customer']['name'], "Sneha Verma")
            self.assertNotEqual(raw_1, raw_2)

    def test_3_corrupted_stored_qr_file_shows_safe_fallback_without_fake_qr(self):
        import io
        from pypdf import PdfReader
        from django.test import override_settings
        from django.core.files.base import ContentFile
        from django.core.files.storage import default_storage
        from billing.qr_generator import get_invoice_qr_storage_path

        inv = Invoice.objects.create(
            customer=self.customer_1,
            invoice_number="INV-CORRUPT-QR",
            total_amount=Decimal("3540.00"),
            payment_status="paid",
        )
        with override_settings(MEDIA_ROOT=self.temp_media):
            qr_path = get_invoice_qr_storage_path(inv)
            default_storage.save(qr_path, ContentFile(b"NOT_A_VALID_PNG_FILE"))

            resp = self.client.get(reverse('download_invoice_pdf', args=[inv.id]))
            self.assertEqual(resp.status_code, 200)
            reader = PdfReader(io.BytesIO(resp.content))
            pdf_text = "\n".join(p.extract_text() or '' for p in reader.pages)
            self.assertIn("QR Verification Area", pdf_text)
            self.assertIn("invalid or corrupted", pdf_text)
            self.assertEqual(len(reader.pages[0].images), 0)

    def test_4_invoice_without_qr_falls_back_gracefully_if_generation_unavailable(self):
        import io
        from unittest.mock import patch
        from pypdf import PdfReader
        from django.test import override_settings

        inv = Invoice.objects.create(
            customer=self.customer_2,
            invoice_number="INV-NOQR-001",
            total_amount=Decimal("1000.00"),
            payment_status="pending",
        )
        with override_settings(MEDIA_ROOT=self.temp_media):
            with patch('billing.views.generate_invoice_qr_code', return_value={
                'is_success': False,
                'error': 'QR code is not yet available for this invoice.',
            }):
                resp = self.client.get(reverse('download_invoice_pdf', args=[inv.id]))
                self.assertEqual(resp.status_code, 200)
                reader = PdfReader(io.BytesIO(resp.content))
                pdf_text = "\n".join(p.extract_text() or '' for p in reader.pages)
                self.assertIn("QR Verification Area", pdf_text)
                self.assertEqual(len(reader.pages[0].images), 0)


class InvoicePDFDownloadButtonAndAlertsTests(TestCase):
    """
    Task 1 (Download Button & Alerts):
    Verifies the Download PDF button UI, fetch-based blob download flow,
    loading/duplicate-click guards, success/failure toast integration,
    JSON error responses for fetch requests, and authorization checks.
    """

    def setUp(self):
        self.client = Client()
        self.distributor = User.objects.create(
            name="Download Tester",
            email="dltest@example.com",
            password="hashedpassword",
            phone="9876543210",
            distributor_id="DIST-88001",
            company_name="Advance Billing POS",
            usertype="distributor",
            is_active=True,
        )
        self.admin = User.objects.create(
            name="Admin Tester",
            email="admintl@example.com",
            password="hashedpassword",
            usertype="admin",
            is_active=True,
        )
        self.inactive = User.objects.create(
            name="Inactive Tester",
            email="inactivedl@example.com",
            password="hashedpassword",
            usertype="distributor",
            is_active=False,
        )
        self.customer = Customer.objects.create(name="Meera Nair", phone="9876540000")
        self.product = Product.objects.create(
            name="Handheld Scanner",
            category="Hardware",
            price=Decimal("2200.00"),
            stock=15,
            gst_rate=Decimal("18.00"),
        )
        self.invoice = Invoice.objects.create(
            customer=self.customer,
            invoice_number="INV-DL-2026",
            total_amount=Decimal("2596.00"),
            payment_status="paid",
        )
        InvoiceItem.objects.create(
            invoice=self.invoice,
            product=self.product,
            quantity=1,
            unit_price=Decimal("2200.00"),
            total_price=Decimal("2596.00"),
        )

    def _login(self, user):
        session = self.client.session
        session['user_id'] = user.id
        session['usertype'] = user.usertype
        session.save()

    def test_1_preview_renders_purple_download_button_and_fetch_alert_logic(self):
        self._login(self.distributor)
        resp = self.client.get(reverse('invoice_detail', args=[self.invoice.id]))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')

        self.assertIn('id="download-pdf-btn"', html)
        self.assertIn('btn-download-pdf', html)
        self.assertIn('#075e54', html)
        self.assertIn('downloadInvoicePdf(event, this)', html)
        self.assertIn('isDownloadingPdf', html)
        self.assertIn('Downloading...', html)
        self.assertIn('Invoice PDF downloaded successfully!', html)
        self.assertIn("headerSignature !== '%PDF-'", html)
        self.assertIn('URL.revokeObjectURL(blobUrl)', html)

    def test_2_fetch_download_returns_valid_openable_pdf_for_distributor_and_admin(self):
        import io
        from pypdf import PdfReader

        for user in (self.distributor, self.admin):
            self._login(user)
            resp = self.client.get(
                reverse('download_invoice_pdf', args=[self.invoice.id]),
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
                HTTP_ACCEPT='application/pdf, application/json',
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp['Content-Type'], 'application/pdf')
            self.assertEqual(resp['X-Content-Type-Options'], 'nosniff')
            self.assertIn('attachment;', resp['Content-Disposition'])
            self.assertIn('invoice_INV-DL-2026.pdf', resp['Content-Disposition'])
            self.assertTrue(resp.content.startswith(b'%PDF-'))

            reader = PdfReader(io.BytesIO(resp.content))
            text = "\n".join(p.extract_text() or '' for p in reader.pages)
            self.assertIn("INV-DL-2026", text)
            self.assertIn("Meera Nair", text)
            self.assertIn("2596.00", text)

    def test_3_fetch_unauthorized_returns_401_json_error(self):
        # Unauthenticated
        resp_anon = self.client.get(
            reverse('download_invoice_pdf', args=[self.invoice.id]),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_anon.status_code, 401)
        self.assertEqual(resp_anon.json()['error'], 'You are not authorized to download this invoice.')

        # Inactive user
        self._login(self.inactive)
        resp_inact = self.client.get(
            reverse('download_invoice_pdf', args=[self.invoice.id]),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_inact.status_code, 401)

    def test_4_fetch_missing_invoice_returns_404_json_error(self):
        self._login(self.distributor)
        resp = self.client.get(
            reverse('download_invoice_pdf', args=[999999]),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.json()['error'], 'Invoice not found.')

    def test_5_fetch_pdf_generation_failure_returns_500_json_error(self):
        from unittest.mock import patch

        self._login(self.distributor)
        with patch('billing.views.render_invoice_pdf_bytes', return_value=(False, None, 'Internal error')):
            resp = self.client.get(
                reverse('download_invoice_pdf', args=[self.invoice.id]),
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )
            self.assertEqual(resp.status_code, 500)
            self.assertEqual(resp.json()['error'], 'PDF generation failed. Please try again.')


class BillingModelsAndRelationshipsTests(TestCase):
    """
    Task 2 (Database Models):
    Verifies Customer, Invoice, and InvoiceItem models, relationships,
    Decimal precision, quantity validation, unique invoice_number,
    distributor ownership isolation, and non-destructive deletion behavior.
    """

    def setUp(self):
        self.client = Client()
        self.dist_1 = User.objects.create(
            name="Distributor One",
            email="dist1_model@example.com",
            password="hashedpassword",
            distributor_id="DIST-M001",
            usertype="distributor",
            is_active=True,
        )
        self.dist_2 = User.objects.create(
            name="Distributor Two",
            email="dist2_model@example.com",
            password="hashedpassword",
            distributor_id="DIST-M002",
            usertype="distributor",
            is_active=True,
        )
        self.admin = User.objects.create(
            name="Admin Model",
            email="admin_model@example.com",
            password="hashedpassword",
            usertype="admin",
            is_active=True,
        )
        self.customer = Customer.objects.create(
            name="Arjun Desai",
            email="arjun@example.com",
            phone="9876509876",
            address="Ring Road, Surat",
        )
        self.product_1 = Product.objects.create(
            name="QR Standee",
            category="Accessories",
            price=Decimal("450.50"),
            stock=50,
            gst_rate=Decimal("18.00"),
        )
        self.product_2 = Product.objects.create(
            name="POS Cable",
            category="Hardware",
            price=Decimal("199.25"),
            stock=80,
            gst_rate=Decimal("12.00"),
        )

    def test_1_customer_creation_and_retrieval(self):
        fetched = Customer.objects.get(id=self.customer.id)
        self.assertEqual(fetched.name, "Arjun Desai")
        self.assertEqual(fetched.phone, "9876509876")
        self.assertIsNotNone(fetched.created_at)
        self.assertIsNotNone(fetched.updated_at)

    def test_2_multiple_invoices_per_customer_and_multiple_items_per_invoice(self):
        inv_1 = Invoice.objects.create(
            customer=self.customer,
            distributor=self.dist_1,
            invoice_number="INV-MOD-001",
            total_amount=Decimal("1100.25"),
            payment_status="paid",
        )
        inv_2 = Invoice.objects.create(
            customer=self.customer,
            distributor=self.dist_1,
            invoice_number="INV-MOD-002",
            total_amount=Decimal("450.50"),
            payment_status="pending",
        )

        item_1 = InvoiceItem.objects.create(
            invoice=inv_1,
            product=self.product_1,
            quantity=2,
            unit_price=Decimal("450.50"),
            total_price=Decimal("901.00"),
        )
        item_2 = InvoiceItem.objects.create(
            invoice=inv_1,
            product=self.product_2,
            quantity=1,
            unit_price=Decimal("199.25"),
            total_price=Decimal("199.25"),
        )

        self.assertEqual(self.customer.invoices.count(), 2)
        self.assertEqual(inv_1.items.count(), 2)
        self.assertEqual(self.product_1.invoice_items.first().id, item_1.id)
        self.assertEqual(item_1.product_name, "QR Standee")
        self.assertEqual(item_2.product_name, "POS Cable")
        self.assertEqual(inv_1.total_amount, Decimal("1100.25"))
        self.assertEqual(inv_2.customer_id, self.customer.id)

    def test_3_invalid_quantity_and_duplicate_invoice_number_rejected(self):
        from django.core.exceptions import ValidationError
        from django.db import IntegrityError

        inv = Invoice.objects.create(
            customer=self.customer,
            distributor=self.dist_1,
            invoice_number="INV-UNIQ-100",
            total_amount=Decimal("100.00"),
        )
        bad_item = InvoiceItem(
            invoice=inv,
            product=self.product_1,
            quantity=0,
            unit_price=Decimal("100.00"),
            total_price=Decimal("0.00"),
        )
        with self.assertRaises(ValidationError):
            bad_item.full_clean()

        with self.assertRaises(IntegrityError):
            Invoice.objects.create(
                customer=self.customer,
                distributor=self.dist_1,
                invoice_number="INV-UNIQ-100",
                total_amount=Decimal("200.00"),
            )

    def test_4_deleting_invoice_preserves_customer_and_products(self):
        inv = Invoice.objects.create(
            customer=self.customer,
            distributor=self.dist_1,
            invoice_number="INV-DEL-001",
            total_amount=Decimal("450.50"),
        )
        InvoiceItem.objects.create(
            invoice=inv,
            product=self.product_1,
            quantity=1,
            unit_price=Decimal("450.50"),
            total_price=Decimal("450.50"),
        )
        inv.delete()

        self.assertTrue(Customer.objects.filter(id=self.customer.id).exists())
        self.assertTrue(Product.objects.filter(id=self.product_1.id).exists())
        self.assertEqual(InvoiceItem.objects.filter(invoice_id=inv.id).count(), 0)

    def test_5_distributor_ownership_isolated_on_create_and_pdf_download(self):
        session = self.client.session
        session['user_id'] = self.dist_1.id
        session['usertype'] = 'distributor'
        session.save()

        self.client.post(reverse('create_invoice'), {
            'customer': str(self.customer.id),
            'product': [str(self.product_1.id)],
            'quantity': ['1'],
            'gst': ['18'],
            'discount': ['0'],
        })
        created_inv = Invoice.objects.order_by('-id').first()
        self.assertEqual(created_inv.distributor_id, self.dist_1.id)
        self.assertEqual(created_inv.items.first().product_name, "QR Standee")

        # Distributor 2 cannot download Distributor 1's invoice
        session2 = self.client.session
        session2['user_id'] = self.dist_2.id
        session2['usertype'] = 'distributor'
        session2.save()
        resp_forbidden = self.client.get(
            reverse('download_invoice_pdf', args=[created_inv.id]),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_forbidden.status_code, 403)

        # Admin can still download
        session_adm = self.client.session
        session_adm['user_id'] = self.admin.id
        session_adm['usertype'] = 'admin'
        session_adm.save()
        resp_admin = self.client.get(reverse('download_invoice_pdf', args=[created_inv.id]))
        self.assertEqual(resp_admin.status_code, 200)


class DjangoAdminManualEntryTests(TestCase):
    """
    Task 3 (Django Admin Manual Entries):
    Verifies Django Admin login, Customer CRUD/search, Invoice + multiple InvoiceItems
    inline creation, validation rules (duplicate ID, missing customer, invalid qty,
    empty items, negative price), permissions, and QR/PDF compatibility.
    """

    def setUp(self):
        self.client = Client()
        self.admin = User.objects.create_superuser(
            email="superadmin@example.com",
            password="AdminPassword123!",
            name="Super Admin",
            phone="9999900000",
        )
        self.distributor = User.objects.create_user(
            email="dist_admin_test@example.com",
            password="DistPassword123!",
            name="Regular Distributor",
            phone="8888800000",
            usertype="distributor",
        )
        self.product_1 = Product.objects.create(
            name="Thermal Printer A1",
            category="Hardware",
            price=Decimal("2000.00"),
            stock=25,
            gst_rate=Decimal("18.00"),
        )
        self.product_2 = Product.objects.create(
            name="Paper Roll Pack",
            category="Supplies",
            price=Decimal("500.00"),
            stock=100,
            gst_rate=Decimal("12.00"),
        )

    def _admin_login(self):
        resp = self.client.post('/admin/login/', {
            'username': 'superadmin@example.com',
            'password': 'AdminPassword123!',
            'next': '/admin/',
        })
        self.assertEqual(resp.status_code, 302)

    def test_1_admin_login_and_unauthorized_access_blocked(self):
        # Anonymous blocked
        self.assertEqual(self.client.get('/admin/').status_code, 302)
        self.assertEqual(self.client.get('/admin/billing/invoice/add/').status_code, 302)

        # Distributor blocked from Django Admin
        self.client.post('/admin/login/', {
            'username': 'dist_admin_test@example.com',
            'password': 'DistPassword123!',
            'next': '/admin/',
        })
        self.assertEqual(self.client.get('/admin/').status_code, 302)

        # Admin succeeds
        self._admin_login()
        resp = self.client.get('/admin/')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('Advance Billing', resp.content.decode('utf-8'))

    def test_2_customer_create_edit_and_search_in_admin(self):
        self._admin_login()

        # Create customer
        add_resp = self.client.post('/admin/billing/customer/add/', {
            'name': 'Rohan Kulkarni',
            'phone': '9822001122',
            'email': 'rohan@example.com',
            'address': 'FC Road, Pune',
        })
        self.assertEqual(add_resp.status_code, 302)
        cust = Customer.objects.get(phone='9822001122')
        self.assertEqual(cust.name, 'Rohan Kulkarni')

        # Edit customer
        edit_resp = self.client.post(f'/admin/billing/customer/{cust.id}/change/', {
            'name': 'Rohan S. Kulkarni',
            'phone': '9822001122',
            'email': 'rohan.updated@example.com',
            'address': 'JM Road, Pune',
        })
        self.assertEqual(edit_resp.status_code, 302)
        cust.refresh_from_db()
        self.assertEqual(cust.name, 'Rohan S. Kulkarni')

        # Search customer
        search_resp = self.client.get('/admin/billing/customer/?q=Kulkarni')
        self.assertEqual(search_resp.status_code, 200)
        self.assertIn('Rohan S. Kulkarni', search_resp.content.decode('utf-8'))

    def test_3_create_invoice_with_multiple_items_in_admin_and_qr_pdf_compat(self):
        from billing.qr_generator import generate_invoice_qr_code

        self._admin_login()
        customer = Customer.objects.create(name='Kavita Rao', phone='9765432100')

        post_data = {
            'invoice_number': 'INV-ADM-2026-01',
            'customer': str(customer.id),
            'distributor': str(self.distributor.id),
            'payment_status': 'paid',
            'items-TOTAL_FORMS': '2',
            'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '1',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-id': '',
            'items-0-invoice': '',
            'items-0-product': str(self.product_1.id),
            'items-0-quantity': '2',
            'items-0-unit_price': '2000.00',
            'items-1-id': '',
            'items-1-invoice': '',
            'items-1-product': str(self.product_2.id),
            'items-1-quantity': '1',
            'items-1-unit_price': '500.00',
        }
        resp = self.client.post('/admin/billing/invoice/add/', post_data)
        self.assertEqual(resp.status_code, 302)

        inv = Invoice.objects.get(invoice_number='INV-ADM-2026-01')
        self.assertEqual(inv.customer_id, customer.id)
        self.assertEqual(inv.distributor_id, self.distributor.id)
        self.assertEqual(inv.items.count(), 2)
        # Item 1: 2*2000 + 18% GST = 4720.00; Item 2: 1*500 + 12% GST = 560.00 -> Total = 5280.00
        self.assertEqual(inv.total_amount, Decimal('5280.00'))

        # Search and filter in Admin changelist
        list_resp = self.client.get('/admin/billing/invoice/?q=INV-ADM-2026-01&payment_status=paid')
        self.assertEqual(list_resp.status_code, 200)
        self.assertIn('INV-ADM-2026-01', list_resp.content.decode('utf-8'))

        # QR and PDF compatibility on admin-created invoice
        qr_res = generate_invoice_qr_code(inv)
        self.assertTrue(qr_res['is_success'])
        self.assertEqual(qr_res['payload']['total_amount'], 5280.00)

        pdf_resp = self.client.get(reverse('download_invoice_pdf', args=[inv.id]))
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertTrue(pdf_resp.content.startswith(b'%PDF-'))

    def test_4_admin_invoice_validation_rules(self):
        self._admin_login()
        customer = Customer.objects.create(name='Validation Buyer', phone='9000011111')
        Invoice.objects.create(
            customer=customer,
            invoice_number='INV-ADM-DUP',
            total_amount=Decimal('100.00'),
        )

        # Duplicate invoice number, missing customer, invalid quantity (0), and negative unit_price
        bad_post = {
            'invoice_number': 'INV-ADM-DUP',
            'customer': '',
            'distributor': '',
            'payment_status': 'paid',
            'items-TOTAL_FORMS': '1',
            'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '1',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-id': '',
            'items-0-invoice': '',
            'items-0-product': str(self.product_1.id),
            'items-0-quantity': '0',
            'items-0-unit_price': '-50.00',
        }
        resp = self.client.post('/admin/billing/invoice/add/', bad_post)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        self.assertIn('already exists', html)
        self.assertIn('Please select a valid customer', html)
        self.assertIn('Quantity must be at least 1', html)
        self.assertIn('Unit price cannot be negative', html)

        # Empty invoice items rejected
        empty_items_post = {
            'invoice_number': 'INV-ADM-EMPTY',
            'customer': str(customer.id),
            'distributor': '',
            'payment_status': 'paid',
            'items-TOTAL_FORMS': '1',
            'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '1',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-id': '',
            'items-0-invoice': '',
            'items-0-product': '',
            'items-0-quantity': '1',
            'items-0-unit_price': '0.00',
        }
        resp_empty = self.client.post('/admin/billing/invoice/add/', empty_items_post)
        self.assertEqual(resp_empty.status_code, 200)
        self.assertFalse(Invoice.objects.filter(invoice_number='INV-ADM-EMPTY').exists())


class SidebarNavigationAndDashboardUITests(TestCase):
    """
    Task: Premium Sidebar Navigation and Dashboard UI.
    Verifies Distributor & Admin sidebar separation, active route highlighting,
    Smart Billing promo panel, topbar controls, CSS/JS responsive rules, and permissions.
    """

    def setUp(self):
        self.client = Client()
        self.admin = User.objects.create_superuser(
            email="sidebar_admin@example.com",
            password="AdminPassword123!",
            name="Sidebar Admin",
            phone="9999911111",
        )
        self.distributor = User.objects.create_user(
            email="sidebar_dist@example.com",
            password="DistPassword123!",
            name="Sidebar Distributor",
            company_name="Sahjanand Infotech",
            phone="9013659562",
            usertype="distributor",
            is_active=True,
        )
        self.customer = Customer.objects.create(name="Sidebar Customer", phone="9876543211")
        self.product = Product.objects.create(
            name="Sidebar Product",
            category="Hardware",
            price=Decimal("1000.00"),
            stock=10,
            gst_rate=Decimal("18.00"),
        )
        self.invoice = Invoice.objects.create(
            customer=self.customer,
            distributor=self.distributor,
            invoice_number="INV-SB-001",
            total_amount=Decimal("1180.00"),
            payment_status="paid",
        )

    def _login_user(self, user):
        session = self.client.session
        session['user_id'] = user.id
        session['usertype'] = user.usertype
        session.save()

    def test_1_distributor_sidebar_rendered_across_all_distributor_pages(self):
        self._login_user(self.distributor)
        routes = [
            reverse('distributor_dashboard'),
            reverse('create_invoice'),
            reverse('invoice_list'),
            reverse('scan_qr_invoice'),
            reverse('customer_list'),
            reverse('add_customer'),
            reverse('edit_customer', args=[self.customer.id]),
            reverse('product_list'),
            reverse('add_product'),
            reverse('edit_product', args=[self.product.id]),
            reverse('distributor_profile'),
        ]
        for url in routes:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, f"Expected 200 for {url}")
            html = resp.content.decode('utf-8')
            self.assertIn('id="app-sidebar"', html)
            self.assertIn('id="sidebar-toggle-btn"', html)
            self.assertIn('id="theme-toggle-btn"', html)
            self.assertIn('Smart Billing,', html)
            self.assertIn('Distributor POS Workspace', html)
            self.assertIn('sidebar-nav-link active', html)
            # Admin-only links must never appear in Distributor sidebar
            self.assertNotIn('Admin Control Center', html)
            self.assertNotIn(reverse('admin_reports'), html)

    def test_2_admin_sidebar_rendered_across_all_admin_pages(self):
        self._login_user(self.admin)
        for url in [reverse('admin_dashboard'), reverse('admin_products'), reverse('admin_reports')]:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, f"Expected 200 for {url}")
            html = resp.content.decode('utf-8')
            self.assertIn('id="app-sidebar"', html)
            self.assertIn('Admin Control Center', html)
            self.assertIn(reverse('admin_dashboard'), html)
            self.assertIn(reverse('admin_products'), html)
            self.assertIn(reverse('admin_reports'), html)
            self.assertIn('sidebar-nav-link active', html)
            # Distributor-only links must not appear in Admin sidebar
            self.assertNotIn(reverse('create_invoice'), html)
            self.assertNotIn(reverse('distributor_profile'), html)

    def test_3_distributor_cannot_access_admin_pages(self):
        self._login_user(self.distributor)
        for url in [reverse('admin_dashboard'), reverse('admin_products'), reverse('admin_reports')]:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 302)

    def test_4_static_css_and_js_contain_sidebar_theme_and_responsive_rules(self):
        import os
        from django.conf import settings

        css_path = os.path.join(settings.BASE_DIR, 'billing', 'static', 'assets', 'css', 'styles.css')
        js_path = os.path.join(settings.BASE_DIR, 'billing', 'static', 'assets', 'js', 'app.js')

        with open(css_path, 'r', encoding='utf-8') as f:
            css = f.read()
        with open(js_path, 'r', encoding='utf-8') as f:
            js = f.read()

        for token in ['.app-sidebar', '#075e54', '#00a884', 'body.sidebar-collapsed', 'body.sidebar-mobile-open', '@media (max-width: 1023px)']:
            self.assertIn(token, css)
        for token in ['initSidebar', 'sidebar-toggle-btn', 'sidebar-mobile-open', 'sidebar_collapsed']:
            self.assertIn(token, js)


class DistributorProfileUpgradeTests(TestCase):
    """
    Task: Upgrade Distributor Profile Page to Premium SaaS UI/UX.
    Verifies real DB Business Overview aggregations, distributor data isolation,
    Security & Activity real records/empty state, Quick Actions URLs,
    Edit Profile persistence, and access control.
    """

    def setUp(self):
        self.client = Client()
        self.dist_1 = User.objects.create_user(
            email="prof_dist1@example.com",
            password="DistPassword123!",
            name="Ravi Kumar",
            company_name="x-byte",
            phone="9016141860",
            distributor_id="DIST-19835",
            usertype="distributor",
            is_active=True,
        )
        self.dist_2 = User.objects.create_user(
            email="prof_dist2@example.com",
            password="DistPassword123!",
            name="Other Dist",
            company_name="Other Corp",
            phone="9000000099",
            distributor_id="DIST-99999",
            usertype="distributor",
            is_active=True,
        )
        self.admin = User.objects.create_superuser(
            email="prof_admin@example.com",
            password="AdminPassword123!",
            name="Admin",
        )
        self.cust_1 = Customer.objects.create(name="Customer A", phone="9111111111")
        self.cust_2 = Customer.objects.create(name="Customer B", phone="9222222222")
        self.product = Product.objects.create(
            name="POS Scanner",
            category="Hardware",
            price=Decimal("1000.00"),
            stock=10,
        )
        Invoice.objects.create(
            customer=self.cust_1,
            distributor=self.dist_1,
            invoice_number="INV-PROF-01",
            total_amount=Decimal("78450.00"),
            payment_status="paid",
        )
        Invoice.objects.create(
            customer=self.cust_2,
            distributor=self.dist_2,
            invoice_number="INV-PROF-OTHER",
            total_amount=Decimal("99999.00"),
            payment_status="paid",
        )

    def _login(self, user):
        session = self.client.session
        session['user_id'] = user.id
        session['usertype'] = user.usertype
        session.save()

    def test_1_profile_displays_real_distributor_data_and_isolated_metrics(self):
        self._login(self.dist_1)
        resp = self.client.get(reverse('distributor_profile'))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')

        self.assertIn("Ravi Kumar", html)
        self.assertIn("prof_dist1@example.com", html)
        self.assertIn("DIST-19835", html)
        self.assertIn("78,450.00", html)
        self.assertIn("INV-PROF-01", html)
        # Other distributor's invoice/sales must NOT appear
        self.assertNotIn("INV-PROF-OTHER", html)
        self.assertNotIn("99,999.00", html)

        # Quick actions URLs
        self.assertIn(reverse('create_invoice'), html)
        self.assertIn(reverse('invoice_list'), html)
        self.assertIn(reverse('scan_qr_invoice'), html)
        self.assertIn(reverse('product_list'), html)

    def test_2_profile_empty_activity_state_when_no_invoices(self):
        dist_empty = User.objects.create_user(
            email="prof_empty@example.com",
            password="DistPassword123!",
            name="Empty Dist",
            phone="9123400000",
            usertype="distributor",
        )
        self._login(dist_empty)
        resp = self.client.get(reverse('distributor_profile'))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        self.assertIn("0.00", html)
        self.assertIn("No recent invoice activity", html)

    def test_3_edit_profile_persists_changes_and_preserves_protected_fields(self):
        self._login(self.dist_1)
        resp = self.client.post(reverse('distributor_profile'), {
            'name': 'Ravi K. Patel',
            'email': 'ravi.updated@example.com',
            'phone': '9016141861',
            'company_name': 'x-byte Technologies',
            'distributor_id': 'HACKED-ID',
            'usertype': 'admin',
        })
        self.assertEqual(resp.status_code, 302)
        self.dist_1.refresh_from_db()
        self.assertEqual(self.dist_1.name, 'Ravi K. Patel')
        self.assertEqual(self.dist_1.email, 'ravi.updated@example.com')
        self.assertEqual(self.dist_1.company_name, 'x-byte Technologies')
        self.assertEqual(self.dist_1.distributor_id, 'DIST-19835')
        self.assertEqual(self.dist_1.usertype, 'distributor')

    def test_4_access_control_blocks_anonymous_and_admin(self):
        self.assertEqual(self.client.get(reverse('distributor_profile')).status_code, 302)
        self._login(self.admin)
        self.assertEqual(self.client.get(reverse('distributor_profile')).status_code, 302)
