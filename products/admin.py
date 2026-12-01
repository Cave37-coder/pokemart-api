from django import forms
from django.contrib import admin
from django.contrib.admin.views.autocomplete import AutocompleteJsonView
from .models import PokemonProduct, Category, PokemonType, Era, CardSet, PokedexCollectionEntry, SiteAnnouncement


# Michael, 2026-08-08: "yes r2 always for images, set in rules!" -- every
# image URL on the site should end up hosted on R2 (images.pokebulk.co.za),
# never left as an external hotlink, same convention upload_set_images.py /
# upload_to_r2.py already use for card/set images. This is the first place
# that convention is wired into a live admin action instead of a one-off
# local script -- paste any URL into logo_url, select the row(s), run
# "Upload logo(s) to R2" from the action dropdown, done.
def _r2_client():
    import boto3
    from botocore.config import Config
    return boto3.client(
        "s3",
        endpoint_url="https://229506129ad4206787dd4d3227608e17.r2.cloudflarestorage.com",
        aws_access_key_id="fdff88cee69c515cf67d4ae275d1bc72",
        aws_secret_access_key="e7122d20bd2ad8121756a86f4165af40be5fd3efe40fbdca5f5ca922bb1ace8f",
        config=Config(signature_version="s3v4"),
        region_name="auto",
    )


R2_BUCKET = "pokebulkcards"
R2_CDN = "https://images.pokebulk.co.za"


def upload_logos_to_r2(modeladmin, request, queryset):
    import requests

    s3 = _r2_client()
    uploaded, skipped, failed = 0, 0, 0
    for era in queryset:
        if not era.logo_url:
            skipped += 1
            continue
        if era.logo_url.startswith(R2_CDN):
            skipped += 1
            continue
        try:
            resp = requests.get(era.logo_url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
            resp.raise_for_status()
            ext = "png" if ".png" in era.logo_url.lower() else "jpg"
            content_type = "image/png" if ext == "png" else "image/jpeg"
            key = f"eras/logos/{era.code}_logo.{ext}"
            s3.put_object(Bucket=R2_BUCKET, Key=key, Body=resp.content, ContentType=content_type)
            era.logo_url = f"{R2_CDN}/{key}"
            era.save(update_fields=["logo_url"])
            uploaded += 1
        except Exception as e:
            failed += 1
            modeladmin.message_user(request, f"{era.code}: failed to upload ({e})", level="error")
    modeladmin.message_user(request, f"Uploaded {uploaded}, skipped {skipped} (blank or already on R2), failed {failed}.")


upload_logos_to_r2.short_description = "Upload logo(s) to R2 (re-host external URLs)"


# 2026-09-16: same re-host action as upload_logos_to_r2 above, for the new
# symbol_url field -- a handful of eras (Base/BW/EX/etc) had logo_url values
# that were actually Bulbapedia wiki PAGE links (not direct image files),
# which this same style of fetch-and-rehost would have silently saved as
# broken/HTML "images". upload_era_images.py (repo root) is the preferred
# path going forward -- it uploads straight from local files on Michael's
# machine instead of re-fetching a pasted URL, so it can't repeat that
# mistake -- but this action is kept for anyone who pastes a good direct
# image URL straight into symbol_url via admin instead.
def upload_symbols_to_r2(modeladmin, request, queryset):
    import requests

    s3 = _r2_client()
    uploaded, skipped, failed = 0, 0, 0
    for era in queryset:
        if not era.symbol_url:
            skipped += 1
            continue
        if era.symbol_url.startswith(R2_CDN):
            skipped += 1
            continue
        try:
            resp = requests.get(era.symbol_url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
            resp.raise_for_status()
            ext = "png" if ".png" in era.symbol_url.lower() else "jpg"
            content_type = "image/png" if ext == "png" else "image/jpeg"
            key = f"eras/symbols/{era.code}_symbol.{ext}"
            s3.put_object(Bucket=R2_BUCKET, Key=key, Body=resp.content, ContentType=content_type)
            era.symbol_url = f"{R2_CDN}/{key}"
            era.save(update_fields=["symbol_url"])
            uploaded += 1
        except Exception as e:
            failed += 1
            modeladmin.message_user(request, f"{era.code}: failed to upload ({e})", level="error")
    modeladmin.message_user(request, f"Uploaded {uploaded}, skipped {skipped} (blank or already on R2), failed {failed}.")


upload_symbols_to_r2.short_description = "Upload symbol(s) to R2 (re-host external URLs)"


# Michael, 2026-08-08: "can django give me place to drop in an image rather,
# i have them downloaded?" -- `logo_file` here is deliberately NOT a real
# model field/ImageField. Railway's filesystem is ephemeral (wiped on every
# redeploy), so anything saved via Django's default local storage would
# just vanish -- this is a plain form-only upload widget; save_model()
# below reads the uploaded bytes straight out of memory and puts them on
# R2 immediately, then sets the real `logo_url` field to the resulting CDN
# URL. Nothing ever touches local disk. Pasting a URL directly into the
# logo_url column (list_editable, unchanged) still works exactly as before
# for anyone who'd rather do that instead.
class EraAdminForm(forms.ModelForm):
    logo_file = forms.ImageField(
        required=False,
        help_text="Upload an image file instead of pasting a URL -- it's uploaded to R2 automatically and Logo url below gets set/replaced.",
    )
    # 2026-09-16: same drop-a-file widget as logo_file above, for the new
    # symbol_url field (the small per-era icon shown on the My Collection
    # era-selection cards).
    symbol_file = forms.ImageField(
        required=False,
        help_text="Upload an image file instead of pasting a URL -- it's uploaded to R2 automatically and Symbol url below gets set/replaced.",
    )

    class Meta:
        model = Era
        fields = "__all__"


@admin.register(Era)
class EraAdmin(admin.ModelAdmin):
    form = EraAdminForm
    list_display = ["code", "name", "symbol_url", "logo_url"]
    list_editable = ["symbol_url", "logo_url"]
    search_fields = ["code", "name"]
    actions = [upload_logos_to_r2, upload_symbols_to_r2]

    def save_model(self, request, obj, form, change):
        uploaded = form.cleaned_data.get("logo_file")
        if uploaded:
            s3 = _r2_client()
            ext = "png" if uploaded.name.lower().endswith("png") else "jpg"
            content_type = "image/png" if ext == "png" else "image/jpeg"
            key = f"eras/logos/{obj.code}_logo.{ext}"
            s3.put_object(Bucket=R2_BUCKET, Key=key, Body=uploaded.read(), ContentType=content_type)
            obj.logo_url = f"{R2_CDN}/{key}"
        symbol_uploaded = form.cleaned_data.get("symbol_file")
        if symbol_uploaded:
            s3 = _r2_client()
            ext = "png" if symbol_uploaded.name.lower().endswith("png") else "jpg"
            content_type = "image/png" if ext == "png" else "image/jpeg"
            key = f"eras/symbols/{obj.code}_symbol.{ext}"
            s3.put_object(Bucket=R2_BUCKET, Key=key, Body=symbol_uploaded.read(), ContentType=content_type)
            obj.symbol_url = f"{R2_CDN}/{key}"
        super().save_model(request, obj, form, change)


@admin.register(CardSet)
class CardSetAdmin(admin.ModelAdmin):
    list_display = ["code", "name", "era", "total_cards", "release_date"]
    list_filter = ["era"]
    search_fields = ["code", "name"]


@admin.register(PokemonType)
class PokemonTypeAdmin(admin.ModelAdmin):
    list_display = ["name"]
    search_fields = ["name"]


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ["name", "slug"]
    search_fields = ["name"]
    prepopulated_fields = {"slug": ("name",)}


class ProductAutocompleteJsonView(AutocompleteJsonView):
    """
    Confirmed via the actual browser Network tab request URL:
    /admin/autocomplete/ is ONE global endpoint owned by AdminSite, shared
    by every autocomplete field across the whole admin -- not something any
    per-model ModelAdmin.get_urls() override can reach (an earlier attempt
    at this fix). This view gets wired in at the project urls.py level
    instead, ahead of admin.site.urls, so Django's resolver matches it
    first. Falls back to default behaviour for any model other than
    PokemonProduct, since this same global URL serves every autocomplete
    field in the admin, not just this one.
    """
    def serialize_result(self, obj, to_field_name):
        if obj.__class__.__name__ == 'PokemonProduct':
            set_label = obj.card_set.name if obj.card_set else 'No Set'
            set_code = f" [{obj.card_set.code}]" if obj.card_set else ''
            number = f" #{obj.card_number}" if obj.card_number else ''
            variant = f" ({obj.variant_override})" if obj.variant_override else ''
            text = f"{obj.name} — {set_label}{set_code}{number}{variant}"
            return {"id": str(getattr(obj, to_field_name)), "text": text}
        return super().serialize_result(obj, to_field_name)


# --- Promo linking (2026-11-05): show promo cards on the checklist of the set they belong to -------------------
def _promo_link_page(modeladmin, request, queryset, title, form_html):
    from django.http import HttpResponse
    from django.middleware.csrf import get_token
    ids = "".join(f'<input type="hidden" name="_selected_action" value="{pk}">' for pk in queryset.values_list("pk", flat=True))
    names = "<br>".join(f"{p.name} <span style='color:#888'>({p.card_set.code if p.card_set else '-'})</span>" for p in queryset[:40])
    more = f"<br>… and {queryset.count() - 40} more" if queryset.count() > 40 else ""
    return HttpResponse(
        f"<html><body style='font-family:sans-serif;max-width:760px;margin:30px auto'>"
        f"<h2>{title}</h2><p>{queryset.count()} promo card(s):</p>"
        f"<div style='background:#f4f4f4;padding:10px;border-radius:6px;font-size:13px;max-height:260px;overflow:auto'>{names}{more}</div>"
        f"<form method='post'><input type='hidden' name='csrfmiddlewaretoken' value='{get_token(request)}'>"
        f"<input type='hidden' name='action' value='{request.POST.get('action')}'>{ids}{form_html}"
        f"<p><button type='submit' name='apply' value='1' style='padding:8px 18px'>Confirm</button> "
        f"<a href='' style='margin-left:10px'>Cancel</a></p></form></body></html>"
    )


@admin.action(description="Link selected promos to a set (shows on that set's checklist)")
def link_promos_to_set(modeladmin, request, queryset):
    from django.contrib import messages
    if request.POST.get("apply"):
        target = CardSet.objects.filter(pk=request.POST.get("target_set")).first()
        if not target:
            messages.error(request, "Pick a set.")
            return None
        n = 0
        for p in queryset:
            if p.card_set_id == target.pk:
                continue
            p.also_in_sets.add(target)
            n += 1
        messages.success(request, f"Linked {n} promo(s) to {target.name} [{target.code}]. Regenerate the checklist data to show them.")
        return None
    options = "".join(f"<option value='{s.pk}'>{s.name} [{s.code}]</option>"
                      for s in CardSet.objects.exclude(code__startswith=("PR-", "SVP", "MEP", "SMP")).order_by("-release_date", "name"))
    return _promo_link_page(modeladmin, request, queryset, "Link promos to a set",
                            f"<p>Belongs to: <select name='target_set'>{options}</select></p>")


@admin.action(description="Unlink selected promos from every set they were linked to")
def unlink_promos(modeladmin, request, queryset):
    from django.contrib import messages
    n = 0
    for p in queryset:
        n += p.also_in_sets.count()
        p.also_in_sets.clear()
    messages.success(request, f"Removed {n} link(s). Regenerate the checklist data.")


class PokemonProductAdminForm(forms.ModelForm):
    # 2026-12-01, Michael: free-typing "Sealed" into the Supertype box (used for all
    # sorts of other things -- card stage, Trainer kind, "Accessory" -- see the
    # Sealed Product fieldset description) risks a silent typo nobody notices.
    # This checkbox is the only thing that writes the literal string "Sealed" --
    # tick it, save, done. Supertype itself stays the same freeform field
    # everywhere else (cards, Energy, Accessory linking untouched).
    mark_as_sealed = forms.BooleanField(
        required=False,
        label="Mark as Sealed Product",
        help_text="Sets Supertype to exactly \"Sealed\" on save -- no typing, no typo risk. "
                   "Untick to clear Supertype back to blank.",
    )

    class Meta:
        model = PokemonProduct
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            self.fields["mark_as_sealed"].initial = (self.instance.supertype == "Sealed")

    def save(self, commit=True):
        instance = super().save(commit=False)
        if self.cleaned_data.get("mark_as_sealed"):
            instance.supertype = "Sealed"
        elif instance.supertype == "Sealed":
            instance.supertype = ""
        if commit:
            instance.save()
            self.save_m2m()
        return instance


@admin.register(PokemonProduct)
class PokemonProductAdmin(admin.ModelAdmin):
    # wanted_by_count: 2026-08-07, community wishlist feature -- lets Michael
    # sort/scan the whole catalog by customer demand (wishlist adds) right
    # here, no separate reporting page needed. Annotated in get_queryset so
    # it's a real DB-level count (sortable via admin_order_field), not a
    # per-row Python query.
    list_display = ["name", "card_set", "sealed_set_name", "variant_override", "price", "stock", "pos_stock", "is_active", "wanted_by_count"]
    list_filter = ["supertype", "card_set__era", "card_set", "card_subtypes", "variant_override", "is_active"]
    search_fields = ["name", "sku", "card_set__name", "card_set__code", "sealed_set_name"]
    list_editable = ["price", "stock"]
    actions = [link_promos_to_set, unlink_promos]
    ordering = ["-card_set__release_date", "card_number"]
    form = PokemonProductAdminForm

    def get_queryset(self, request):
        from django.db.models import Count
        return super().get_queryset(request).annotate(_wanted_by_count=Count('wishlisted_by'))

    @admin.display(description="Wanted by", ordering="_wanted_by_count")
    def wanted_by_count(self, obj):
        return obj._wanted_by_count

    fieldsets = [
        ("Card Info", {
            "fields": ["sku", "name", "name_japanese", "card_set", "card_number",
                      "variant_override", "supertype", "rarity", "hp", "stock", "pos_stock", "is_active"]
        }),
        ("Sealed Product (tins, boxes, bundles, ETBs)", {
            "fields": ["mark_as_sealed", "sealed_set_name", "card_subtypes"],
            "description": (
                "Only used when Supertype above is set to exactly &quot;Sealed&quot; (case matters -- "
                "custom_collections.py, sealed_collection.py and the sync commands all match it exactly) "
                "and Card set is left blank, the same way sync_sealed_catalog creates these rows. Sealed "
                "Set Name is the set/product line, e.g. &quot;Mega Evolution&quot;; Card Subtypes is the "
                "product type, e.g. &quot;Tin&quot;, &quot;Booster Box&quot;, &quot;Elite Trainer Box&quot;."
            ),
        }),
        ("Standard Prices (ZAR)", {
            "fields": ["price", "price_locked", "price_normal", "price_holo", "price_reverse_holo", "price_first_edition"],
            "description": "Tick Price Locked to keep a manually-set price -- the nightly TCGCSV price sync and sync_sealed_catalog will never overwrite a locked row's price.",
        }),
        ("Ball Variant Prices (ZAR)", {
            "fields": ["price_pokeball", "price_masterball", "price_friendball",
                      "price_loveball", "price_quickball", "price_duskball"],
            "description": "Set individual prices for each ball variant. Also update the Price field above.",
        }),
        ("Images", {
            "fields": ["image_url", "image_small_url"],
            "classes": ["collapse"]
        }),
        ("Attacks & Abilities", {
            "fields": ["ability_name", "ability_type", "ability_text",
                      "attack_1_name", "attack_1_damage", "attack_1_text",
                      "attack_2_name", "attack_2_damage", "attack_2_text"],
            "classes": ["collapse"]
        }),
    ]


@admin.register(PokedexCollectionEntry)
class PokedexCollectionEntryAdmin(admin.ModelAdmin):
    # Separate from Checklists (see products/models.py) -- this is Michael's
    # visibility into customers' personal Pokedex "owned" marks.
    list_display = ["user", "product", "added_at"]
    list_filter = ["added_at"]
    search_fields = ["user__username", "product__name"]
    autocomplete_fields = ["product"]
    raw_id_fields = ["user"]


@admin.register(SiteAnnouncement)
class SiteAnnouncementAdmin(admin.ModelAdmin):
    # 2026-09-03, Michael: lets him log a restock or announcement, tagged
    # with the date it counts toward -- send_monthly_update_email pulls
    # whatever falls in the current month into the digest email.
    list_display = ["title", "kind", "date", "product"]
    list_filter = ["kind", "date"]
    search_fields = ["title", "body"]
    autocomplete_fields = ["product"]
    date_hierarchy = "date"
