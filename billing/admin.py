from decimal import Decimal, ROUND_HALF_UP
from django import forms
from django.contrib import admin
from django.contrib.auth.models import User as AuthUser
from django.core.exceptions import ValidationError
from billing.models import User, OTP, Customer, Product, Invoice, InvoiceItem


class BillingAdminLogMixin:
    """
    Prevent django_admin_log IntegrityError when authenticated via custom
    billing.models.User (whose IDs are not in auth_user).
    """

    def log_addition(self, request, obj, message):
        if isinstance(request.user, AuthUser):
            return super().log_addition(request, obj, message)
        return None

    def log_change(self, request, obj, message):
        if isinstance(request.user, AuthUser):
            return super().log_change(request, obj, message)
        return None

    def log_deletion(self, request, obj, object_repr):
        if isinstance(request.user, AuthUser):
            return super().log_deletion(request, obj, object_repr)
        return None


admin.site.site_header = "Advance Billing System Admin"
admin.site.site_title = "Advance Billing Admin"
admin.site.index_title = "Advance Billing & Invoice Management"


class InvoiceAdminForm(forms.ModelForm):
    class Meta:
        model = Invoice
        fields = '__all__'

    def clean_invoice_number(self):
        inv_num = (self.cleaned_data.get('invoice_number') or '').strip()
        if not inv_num:
            raise ValidationError("Invoice number is required.")
        qs = Invoice.objects.filter(invoice_number__iexact=inv_num)
        if self.instance and self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise ValidationError(f"An invoice with number '{inv_num}' already exists.")
        return inv_num

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get('customer'):
            raise ValidationError({'customer': "Please select a valid customer."})
        return cleaned


class InvoiceItemInlineForm(forms.ModelForm):
    class Meta:
        model = InvoiceItem
        fields = ('product', 'quantity', 'unit_price')

    def clean_quantity(self):
        qty = self.cleaned_data.get('quantity')
        if qty is None or qty < 1:
            raise ValidationError("Quantity must be at least 1.")
        return qty

    def clean_unit_price(self):
        price = self.cleaned_data.get('unit_price')
        if price is not None and price < Decimal('0.00'):
            raise ValidationError("Unit price cannot be negative.")
        return price

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get('DELETE', False):
            product = cleaned.get('product')
            if not product:
                raise ValidationError({'product': "Please select a product."})
        return cleaned


class InvoiceItemInlineFormSet(forms.BaseInlineFormSet):
    def clean(self):
        super().clean()
        active_items = 0
        for form in self.forms:
            if not hasattr(form, 'cleaned_data') or not form.cleaned_data:
                continue
            if form.cleaned_data.get('DELETE', False):
                continue
            if form.cleaned_data.get('product'):
                active_items += 1
        if active_items < 1:
            raise ValidationError("An invoice must contain at least one invoice item.")


class InvoiceItemInline(admin.TabularInline):
    model = InvoiceItem
    form = InvoiceItemInlineForm
    formset = InvoiceItemInlineFormSet
    extra = 1
    min_num = 1
    validate_min = True
    fields = ('product', 'product_name', 'quantity', 'unit_price', 'total_price')
    readonly_fields = ('product_name', 'total_price')
    autocomplete_fields = ('product',)


@admin.register(Customer)
class CustomerAdmin(BillingAdminLogMixin, admin.ModelAdmin):
    list_display = ('id', 'name', 'phone', 'email', 'created_at', 'updated_at')
    list_display_links = ('id', 'name')
    search_fields = ('name', 'phone', 'email', 'address')
    list_filter = ('created_at',)
    readonly_fields = ('created_at', 'updated_at')
    ordering = ('-created_at', '-id')
    fieldsets = (
        ('Customer Information', {
            'fields': ('name', 'phone', 'email', 'address'),
        }),
        ('Timestamps', {
            'fields': ('created_at', 'updated_at'),
            'classes': ('collapse',),
        }),
    )


@admin.register(Product)
class ProductAdmin(BillingAdminLogMixin, admin.ModelAdmin):
    list_display = ('id', 'name', 'category', 'price', 'gst_rate', 'stock', 'created_at')
    list_display_links = ('id', 'name')
    search_fields = ('name', 'category')
    list_filter = ('category', 'created_at')
    readonly_fields = ('created_at',)
    ordering = ('name',)


@admin.register(Invoice)
class InvoiceAdmin(BillingAdminLogMixin, admin.ModelAdmin):
    form = InvoiceAdminForm
    inlines = [InvoiceItemInline]
    list_display = ('id', 'invoice_number', 'customer', 'distributor', 'total_amount', 'payment_status', 'created_at')
    list_display_links = ('id', 'invoice_number')
    search_fields = ('invoice_number', 'customer__name', 'customer__phone', 'distributor__name', 'distributor__email')
    list_filter = ('payment_status', 'created_at', 'distributor')
    date_hierarchy = 'created_at'
    readonly_fields = ('total_amount', 'created_at', 'updated_at')
    autocomplete_fields = ('customer', 'distributor')
    ordering = ('-created_at', '-id')
    fieldsets = (
        ('Invoice Information', {
            'fields': ('invoice_number', 'customer', 'distributor', 'payment_status'),
        }),
        ('Totals & Timestamps', {
            'fields': ('total_amount', 'created_at', 'updated_at'),
        }),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('customer', 'distributor').prefetch_related('items__product')

    def save_model(self, request, obj, form, change):
        if not obj.distributor_id and isinstance(request.user, User):
            obj.distributor = request.user
        super().save_model(request, obj, form, change)

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        invoice = form.instance
        TWO_PLACES = Decimal('0.01')
        overall_total = Decimal('0.00')

        for item in invoice.items.select_related('product').all():
            unit_price = item.unit_price
            if (unit_price is None or unit_price <= Decimal('0.00')) and item.product_id:
                unit_price = Decimal(str(item.product.price)).quantize(TWO_PLACES)
                item.unit_price = unit_price

            subtotal = Decimal(str(unit_price)) * Decimal(item.quantity)
            gst_rate = (
                Decimal(str(item.product.gst_rate))
                if (item.product_id and item.product.gst_rate is not None)
                else Decimal('0.00')
            )
            gst_amount = subtotal * (gst_rate / Decimal('100'))
            line_total = (subtotal + gst_amount).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

            item.product_name = item.product.name if item.product_id else item.product_name
            item.total_price = line_total
            item.save()
            overall_total += line_total

        invoice.total_amount = overall_total.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        invoice.save(update_fields=['total_amount', 'updated_at'])


@admin.register(InvoiceItem)
class InvoiceItemAdmin(BillingAdminLogMixin, admin.ModelAdmin):
    list_display = ('id', 'invoice', 'product', 'product_name', 'quantity', 'unit_price', 'total_price', 'created_at')
    list_filter = ('created_at',)
    search_fields = ('invoice__invoice_number', 'product__name', 'product_name')
    readonly_fields = ('product_name', 'total_price', 'created_at')


@admin.register(User)
class UserAdmin(BillingAdminLogMixin, admin.ModelAdmin):
    list_display = ('id', 'email', 'name', 'company_name', 'usertype', 'distributor_id', 'is_active')
    list_filter = ('usertype', 'is_active')
    search_fields = ('email', 'name', 'company_name', 'distributor_id', 'phone')


@admin.register(OTP)
class OTPAdmin(BillingAdminLogMixin, admin.ModelAdmin):
    list_display = ('id', 'identity', 'otp', 'is_verified', 'created_at')
    list_filter = ('is_verified', 'created_at')
    search_fields = ('identity',)
