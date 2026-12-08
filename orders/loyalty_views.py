"""Bulk Bucks API (2026-12-08). Customer: GET /api/loyalty/, POST /api/loyalty/redeem/.
Staff: /api/orders/admin/loyalty/{settings,lookup,adjust}/."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db.models import Q
from rest_framework.permissions import IsAdminUser, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import loyalty
from .models import LoyaltyTransaction


def _row(t):
    return {'id': t.id, 'date': t.created_at.isoformat(), 'kind': t.kind, 'kind_display': t.get_kind_display(),
            'points': t.points, 'note': t.note, 'order_id': t.order_id,
            'expires_at': t.expires_at.isoformat() if t.expires_at else None}


def _summary(user, history=50):
    s = loyalty.get_settings()
    bal = loyalty.balance(user)
    steps = bal // s.redeem_bucks if s.redeem_bucks else 0
    exp_at, exp_pts = loyalty.next_expiry(user)
    return {
        'enabled': s.enabled, 'balance': bal,
        'redeemable_bucks': steps * s.redeem_bucks,
        'redeemable_value': str((Decimal(steps) * s.redeem_credit).quantize(Decimal('0.01'))),
        'redeem_bucks': s.redeem_bucks, 'redeem_credit': str(s.redeem_credit),
        'rand_per_buck': str(s.rand_per_buck), 'expiry_months': s.expiry_months,
        'next_expiry': exp_at.isoformat() if exp_at else None, 'next_expiry_bucks': exp_pts,
        'history': [_row(t) for t in LoyaltyTransaction.objects.filter(user=user)[:history]],
    }


class LoyaltyView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(_summary(request.user))


class LoyaltyRedeemView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        try:
            value = loyalty.redeem(request.user, request.data.get('points'))
        except (loyalty.LoyaltyError, TypeError, ValueError) as e:
            return Response({'error': str(e) or 'Could not redeem.'}, status=400)
        d = _summary(request.user)
        d['redeemed_value'] = str(value)
        return Response(d)


class AdminLoyaltySettingsView(APIView):
    permission_classes = [IsAdminUser]
    FIELDS = ('enabled', 'rand_per_buck', 'redeem_bucks', 'redeem_credit', 'expiry_months',
              'exclude_sale_items', 'exclude_credit_portion', 'exclude_no_credit_cards')

    def _data(self, s):
        return {k: (str(getattr(s, k)) if isinstance(getattr(s, k), Decimal) else getattr(s, k)) for k in self.FIELDS}

    def get(self, request):
        return Response(self._data(loyalty.get_settings()))

    def post(self, request):
        s = loyalty.get_settings()
        d = request.data
        try:
            if 'rand_per_buck' in d:
                v = Decimal(str(d['rand_per_buck']))
                if v <= 0:
                    raise ValueError
                s.rand_per_buck = v
            if 'redeem_credit' in d:
                v = Decimal(str(d['redeem_credit']))
                if v <= 0:
                    raise ValueError
                s.redeem_credit = v
            if 'redeem_bucks' in d:
                v = int(d['redeem_bucks'])
                if v <= 0:
                    raise ValueError
                s.redeem_bucks = v
            if 'expiry_months' in d:
                v = int(d['expiry_months'])
                if v < 0:
                    raise ValueError
                s.expiry_months = v
        except (ValueError, ArithmeticError):
            return Response({'error': 'Check the numbers: they must be positive.'}, status=400)
        for k in ('enabled', 'exclude_sale_items', 'exclude_credit_portion', 'exclude_no_credit_cards'):
            if k in d:
                setattr(s, k, bool(d[k]))
        s.save()
        return Response(self._data(s))


class AdminLoyaltyLookupView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        q = (request.query_params.get('q') or '').strip()
        if len(q) < 2:
            return Response({'users': []})
        U = get_user_model()
        users = U.objects.filter(Q(username__icontains=q) | Q(email__icontains=q) |
                                 Q(first_name__icontains=q) | Q(last_name__icontains=q))[:8]
        out = []
        for u in users:
            out.append({'id': u.pk, 'name': u.get_full_name() or u.username, 'username': u.username, 'email': u.email,
                        'balance': loyalty.balance(u),
                        'history': [_row(t) for t in LoyaltyTransaction.objects.filter(user=u)[:15]]})
        return Response({'users': out})


class AdminLoyaltyAdjustView(APIView):
    permission_classes = [IsAdminUser]

    def post(self, request):
        U = get_user_model()
        try:
            u = U.objects.get(pk=request.data.get('user_id'))
            loyalty.adjust(u, request.data.get('points'), request.data.get('note') or '', by=request.user)
        except U.DoesNotExist:
            return Response({'error': 'Customer not found.'}, status=404)
        except (loyalty.LoyaltyError, TypeError, ValueError) as e:
            return Response({'error': str(e) or 'Could not adjust.'}, status=400)
        return Response({'balance': loyalty.balance(u)})
