'use client';

import { useEffect, useState } from 'react';
import { useRouter, useParams } from 'next/navigation';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Textarea } from '@/components/ui/textarea';
import api, {
  getOrder,
  updateOrder,
  deleteOrder,
  previewQuotePdf,
  getOrderDepositInvoicePdf,
  getOrderPaidInFullInvoicePdf,
  fetchOrderDepositInvoiceBlob,
  fetchOrderPaidInFullInvoiceBlob,
  pushOrderToXero,
  sendAccessSheet,
  undoAccessSheet,
  sendOrderToProduction,
  getCompanySettings,
} from '@/lib/api';
import { CompanySettings, Order, OrderItem, Customer } from '@/lib/types';
import { toast } from 'sonner';
import Link from 'next/link';
import { formatDateTime } from '@/lib/utils';
import { isDepositPaid, isPaidInFull } from '@/lib/orderPayment';
import { ArrowLeft, ChevronDown, ExternalLink, CheckCircle, Circle, Eye, FileDown, Mail, Upload, Copy, Link2, Send, Trash2, CreditCard, Undo2, Plus } from 'lucide-react';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import ComposeEmailDialog from '@/components/ComposeEmailDialog';
import SendQuoteEmailDialog from '@/components/SendQuoteEmailDialog';
import SendPaymentLinkDialog from '@/components/SendPaymentLinkDialog';
import SendReviewRequestDialog from '@/components/SendReviewRequestDialog';
import AddExtraItemsDialog from '@/components/AddExtraItemsDialog';
import NinoxBadge from '@/components/NinoxBadge';
import FilesCard from '@/components/FilesCard';
import ReviewRequestSection from '@/components/ReviewRequestSection';
import PrizeDrawStaffPanel from '@/components/PrizeDrawStaffPanel';

function formatCurrency(amount: number, currency: string = 'GBP'): string {
  return new Intl.NumberFormat('en-GB', {
    style: 'currency',
    currency,
    minimumFractionDigits: 2,
  }).format(amount);
}

/** Matches API send-to-production address check (line 1, city, postcode). */
function customerHasFullAddressForProduction(customer: Customer | null): boolean {
  if (!customer) return false;
  const line1 = (customer.address_line1 ?? '').trim();
  const city = (customer.city ?? '').trim();
  const postcode = (customer.postcode ?? '').trim();
  return !!(line1 && city && postcode);
}

function orderHasFullDeliveryAddress(order: Order | null): boolean {
  if (!order) return false;
  const line1 = (order.delivery_address_line1 ?? '').trim();
  const city = (order.delivery_city ?? '').trim();
  const postcode = (order.delivery_postcode ?? '').trim();
  return !!(line1 && city && postcode);
}

type StatusKey = 'deposit_paid' | 'balance_paid' | 'paid_in_full' | 'installation_booked' | 'installation_completed';

export default function OrderDetailPage() {
  const router = useRouter();
  const params = useParams();
  const orderId = parseInt(params.id as string);

  const [order, setOrder] = useState<Order | null>(null);
  const [customer, setCustomer] = useState<Customer | null>(null);
  const [loading, setLoading] = useState(true);
  const [updating, setUpdating] = useState<StatusKey | null>(null);
  const [pushingXero, setPushingXero] = useState(false);
  const [sendingAccessSheet, setSendingAccessSheet] = useState(false);
  const [undoingAccessSheet, setUndoingAccessSheet] = useState(false);
  const [sendingToProduction, setSendingToProduction] = useState(false);
  const [sendReviewRequestOpen, setSendReviewRequestOpen] = useState(false);
  const [addExtraItemsOpen, setAddExtraItemsOpen] = useState(false);
  const [companySettings, setCompanySettings] = useState<CompanySettings | null>(null);
  const [notesDraft, setNotesDraft] = useState('');
  const [useAlternateDeliveryAddressDraft, setUseAlternateDeliveryAddressDraft] = useState(false);
  const [deliveryAddressLine1Draft, setDeliveryAddressLine1Draft] = useState('');
  const [deliveryAddressLine2Draft, setDeliveryAddressLine2Draft] = useState('');
  const [deliveryCityDraft, setDeliveryCityDraft] = useState('');
  const [deliveryCountyDraft, setDeliveryCountyDraft] = useState('');
  const [deliveryPostcodeDraft, setDeliveryPostcodeDraft] = useState('');
  const [deliveryCountryDraft, setDeliveryCountryDraft] = useState('United Kingdom');
  const [deliveryLocationNotesDraft, setDeliveryLocationNotesDraft] = useState('');
  const [deliveryWhat3WordsDraft, setDeliveryWhat3WordsDraft] = useState('');
  const [savingNotes, setSavingNotes] = useState(false);
  const [composeEmailOpen, setComposeEmailOpen] = useState(false);
  const [composeEmailInitialAttachments, setComposeEmailInitialAttachments] = useState<File[]>([]);
  const [composeEmailInitialSubject, setComposeEmailInitialSubject] = useState<string>('');
  const [sendEmailDialogOpen, setSendEmailDialogOpen] = useState(false);
  const [sendPaymentLinkOpen, setSendPaymentLinkOpen] = useState(false);
  const [deleteLoading, setDeleteLoading] = useState(false);

  useEffect(() => {
    if (orderId) {
      void fetchOrder();
      void getCompanySettings().then(setCompanySettings).catch(() => setCompanySettings(null));
    }
  }, [orderId]);

  useEffect(() => {
    if (!order) return;
    setNotesDraft(order.notes ?? '');
    setUseAlternateDeliveryAddressDraft(order.use_alternate_delivery_address ?? false);
    setDeliveryAddressLine1Draft(order.delivery_address_line1 ?? '');
    setDeliveryAddressLine2Draft(order.delivery_address_line2 ?? '');
    setDeliveryCityDraft(order.delivery_city ?? '');
    setDeliveryCountyDraft(order.delivery_county ?? '');
    setDeliveryPostcodeDraft(order.delivery_postcode ?? '');
    setDeliveryCountryDraft(order.delivery_country ?? 'United Kingdom');
    setDeliveryLocationNotesDraft(order.delivery_location_notes ?? '');
    setDeliveryWhat3WordsDraft(order.delivery_what3words ?? '');
  }, [order]);

  const fetchOrder = async () => {
    try {
      setLoading(true);
      const response = await getOrder(orderId);
      setOrder(response);
      if (response.customer_id) {
        try {
          const cust = await api.get(`/api/customers/${response.customer_id}`);
          setCustomer(cust.data);
        } catch {
          setCustomer(null);
        }
      }
    } catch (error: any) {
      toast.error('Failed to load order');
      if (error.response?.status === 401) router.push('/login');
      else if (error.response?.status === 404) router.push('/orders');
    } finally {
      setLoading(false);
    }
  };

  const toggleStatus = async (key: StatusKey) => {
    if (!order) return;
    const current =
      key === 'deposit_paid'
        ? isDepositPaid(order)
        : key === 'paid_in_full'
          ? isPaidInFull(order)
          : (order[key] ?? false);
    const next = !current;
    try {
      setUpdating(key);
      const updated = await updateOrder(orderId, { [key]: next });
      setOrder(updated);
      toast.success(`${key.replace('_', ' ')} ${next ? 'marked' : 'cleared'}`);
    } catch (error: any) {
      toast.error(error.response?.data?.detail || `Failed to update ${key}`);
    } finally {
      setUpdating(null);
    }
  };

  const handleDepositInvoice = async () => {
    try {
      await getOrderDepositInvoicePdf(orderId);
      toast.success('Deposit invoice downloaded');
    } catch (error: any) {
      toast.error(error.response?.data?.detail || 'Failed to download invoice');
    }
  };

  const handlePaidInFullInvoice = async () => {
    try {
      await getOrderPaidInFullInvoicePdf(orderId);
      toast.success('Paid in full invoice downloaded');
    } catch (error: any) {
      toast.error(error.response?.data?.detail || 'Failed to download invoice');
    }
  };

  const handleDownloadPdf = async () => {
    if (!order) return;
    try {
      if (isPaidInFull(order) && order.invoice_number) {
        await handlePaidInFullInvoice();
      } else if (isDepositPaid(order) && order.invoice_number) {
        await handleDepositInvoice();
      } else if (order.quote_id) {
        await previewQuotePdf(order.quote_id, {
          includeSpecSheets: false,
          includeOptionalExtras: false,
        });
        toast.info('No invoice yet; showing quote. Mark deposit or paid in full to generate invoice.');
      } else {
        toast.error('No invoice or quote available for this add-on order.');
      }
    } catch (error: any) {
      toast.error(error.response?.data?.detail || error.message || 'Failed to download PDF');
    }
  };

  const handleAttachDepositInvoiceToEmail = async () => {
    if (!customer || !order) return;
    try {
      const blob = await fetchOrderDepositInvoiceBlob(orderId);
      const file = new File([blob], `Invoice_Deposit_${orderId}.pdf`, { type: 'application/pdf' });
      setComposeEmailInitialAttachments([file]);
      setComposeEmailInitialSubject(order.order_number ? `Invoice - Order #${order.order_number}` : '');
      setComposeEmailOpen(true);
    } catch (error: any) {
      toast.error(error.response?.data?.detail || 'Failed to load invoice');
    }
  };

  const handleAttachPaidInFullInvoiceToEmail = async () => {
    if (!customer || !order) return;
    try {
      const blob = await fetchOrderPaidInFullInvoiceBlob(orderId);
      const file = new File([blob], `Invoice_PaidInFull_${orderId}.pdf`, { type: 'application/pdf' });
      setComposeEmailInitialAttachments([file]);
      setComposeEmailInitialSubject(order.order_number ? `Invoice - Order #${order.order_number}` : '');
      setComposeEmailOpen(true);
    } catch (error: any) {
      toast.error(error.response?.data?.detail || 'Failed to load invoice');
    }
  };

  const handlePushToXero = async () => {
    try {
      setPushingXero(true);
      const result = await pushOrderToXero(orderId);
      await fetchOrder();
      toast.success(result.message || 'Pushed to XERO successfully');
    } catch (error: any) {
      toast.error(error.response?.data?.detail || 'Failed to push to XERO');
    } finally {
      setPushingXero(false);
    }
  };

  const handleSendAccessSheet = async () => {
    try {
      setSendingAccessSheet(true);
      const result = await sendAccessSheet(orderId);
      setOrder((prev) =>
        prev
          ? {
              ...prev,
              access_sheet: {
                access_sheet_url: result.access_sheet_url,
                completed: false,
                completed_at: null,
                answers: null,
              },
            }
          : prev
      );
      if (result.access_sheet_url) {
        await navigator.clipboard.writeText(result.access_sheet_url);
        toast.success('Access sheet link copied to clipboard');
      }
    } catch (error: any) {
      toast.error(error.response?.data?.detail || 'Failed to get access sheet link');
    } finally {
      setSendingAccessSheet(false);
    }
  };

  const handleSendReviewRequest = () => {
    setSendReviewRequestOpen(true);
  };

  const handleSendToProduction = async () => {
    try {
      setSendingToProduction(true);
      const result = await sendOrderToProduction(orderId);
      setOrder((prev) =>
        prev
          ? {
              ...prev,
              sent_to_production_at: result.sent_to_production_at ?? prev.sent_to_production_at,
              sent_to_production_by_id:
                result.sent_to_production_by_id ?? prev.sent_to_production_by_id,
              sent_to_production_by_name:
                result.sent_to_production_by_name ?? prev.sent_to_production_by_name,
            }
          : prev
      );
      toast.success('Order sent to production');
    } catch (error: any) {
      toast.error(error.response?.data?.detail || 'Failed to send to production');
    } finally {
      setSendingToProduction(false);
    }
  };

  const handleSaveOrderNotes = async () => {
    try {
      setSavingNotes(true);
      const updated = await updateOrder(orderId, {
        notes: notesDraft,
        use_alternate_delivery_address: useAlternateDeliveryAddressDraft,
        delivery_address_line1: useAlternateDeliveryAddressDraft ? deliveryAddressLine1Draft : null,
        delivery_address_line2: useAlternateDeliveryAddressDraft ? deliveryAddressLine2Draft : null,
        delivery_city: useAlternateDeliveryAddressDraft ? deliveryCityDraft : null,
        delivery_county: useAlternateDeliveryAddressDraft ? deliveryCountyDraft : null,
        delivery_postcode: useAlternateDeliveryAddressDraft ? deliveryPostcodeDraft : null,
        delivery_country: useAlternateDeliveryAddressDraft ? deliveryCountryDraft : null,
        delivery_location_notes: useAlternateDeliveryAddressDraft ? deliveryLocationNotesDraft : null,
        delivery_what3words: useAlternateDeliveryAddressDraft ? deliveryWhat3WordsDraft : null,
      });
      setOrder(updated);
      toast.success('Production details saved');
    } catch (error: any) {
      toast.error(error.response?.data?.detail || 'Failed to save notes');
    } finally {
      setSavingNotes(false);
    }
  };

  const handleCopyAccessSheetLink = () => {
    const url = order?.access_sheet?.access_sheet_url;
    if (url) {
      navigator.clipboard.writeText(url).then(() => toast.success('Link copied to clipboard'));
    }
  };

  const handleUndoAccessSheet = async () => {
    if (!order?.access_sheet) return;
    const completed = order.access_sheet.completed;
    const warning = completed
      ? 'Undo this access sheet? The customer link will stop working and their submitted answers will be permanently removed. You can send a new access sheet afterwards. This cannot be undone.'
      : 'Undo this access sheet? The customer link will stop working. You can send a new access sheet afterwards. This cannot be undone.';
    if (!window.confirm(warning)) return;

    setUndoingAccessSheet(true);
    try {
      await undoAccessSheet(orderId);
      setOrder((prev) => (prev ? { ...prev, access_sheet: null } : prev));
      toast.success('Access sheet undone');
    } catch (error: any) {
      toast.error(error.response?.data?.detail || 'Failed to undo access sheet');
    } finally {
      setUndoingAccessSheet(false);
    }
  };

  const handleDeleteOrder = async () => {
    if (!order) return;
    if (
      !window.confirm(
        `Delete order ${order.order_number} permanently? The quote will remain; this cannot be undone.`
      )
    ) {
      return;
    }
    setDeleteLoading(true);
    try {
      await deleteOrder(orderId);
      toast.success('Order removed');
      router.push('/orders');
    } catch (error: any) {
      const detail = error.response?.data?.detail;
      toast.error(typeof detail === 'string' ? detail : 'Failed to delete order');
    } finally {
      setDeleteLoading(false);
    }
  };

  const accessSheetLabels: Record<string, string> = {
    access_4x4_trailer: 'Access suitable for 4x4 and trailer',
    access_4x4_notes: 'Notes',
    drive_near_build: 'Can drive near build position',
    drive_near_build_notes: 'Notes',
    permission_drive_land: 'Permission to drive on land',
    permission_drive_land_notes: 'Notes',
    balances_paid_before: 'Balances paid before delivery',
    balances_paid_before_notes: 'Notes',
    horses_contained: 'Horses contained during install',
    horses_contained_notes: 'Notes',
    site_level: 'Site level',
    site_level_notes: 'Notes',
    area_clear: 'Area clear of grass/shrubs',
    area_clear_notes: 'Notes',
    ground_type: 'Ground type',
    brickwork_if_concrete: 'Brickwork if concrete',
    brickwork_notes: 'Notes',
    electricity_available: 'Electricity onsite',
    electricity_notes: 'Notes',
    toilet_facilities: 'Toilet facilities',
    toilet_notes: 'Notes',
    customer_signature: 'Customer signature',
    notes: 'Additional notes',
  };

  const formatAnswerKey = (key: string) =>
    accessSheetLabels[key] || key.replace(/_/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());

  const GROUND_TYPE_LABELS: Record<string, string> = {
    NEW_CONCRETE: 'New Concrete',
    OLD_CONCRETE: 'Old Concrete',
    GRASS_FIELD: 'Grass/Field',
    HARDCORE: 'Hardcore',
  };

  if (loading) {
    return (
      <div className="min-h-screen">
        <div className="container mx-auto px-4 sm:px-6 py-8">
          <div className="text-center py-12 text-muted-foreground">Loading...</div>
        </div>
      </div>
    );
  }

  if (!order) {
    return (
      <div className="min-h-screen">
        <div className="container mx-auto px-4 sm:px-6 py-8">
          <div className="text-center py-12 text-muted-foreground">Order not found</div>
        </div>
      </div>
    );
  }

  const depositSatisfied = isDepositPaid(order);
  const paidInFullSatisfied = isPaidInFull(order);
  const addressComplete =
    order.fulfillment_method === 'COLLECTION'
      ? true
      : order.use_alternate_delivery_address
        ? orderHasFullDeliveryAddress(order)
        : customerHasFullAddressForProduction(customer);
  const canSendToProduction = depositSatisfied && addressComplete;

  return (
    <div className="min-h-screen">
      <main className="container mx-auto px-4 sm:px-6 py-8">
        <div className="mb-6">
          <Button variant="ghost" onClick={() => router.back()} className="mb-4">
            <ArrowLeft className="h-4 w-4 mr-2" />
            Back
          </Button>

          {/* Add-on banner if this is an add-on order */}
          {order.parent_order_id && (
            <div className="mb-4 p-3 bg-blue-50 dark:bg-blue-950/30 border border-blue-200 dark:border-blue-800 rounded-lg">
              <div className="flex items-center gap-2 text-blue-900 dark:text-blue-100">
                <span className="font-medium">Add-on to</span>
                <Link
                  href={`/orders/${order.parent_order_id}`}
                  className="font-semibold underline hover:no-underline"
                >
                  {order.parent_order_number || `Order #${order.parent_order_id}`}
                </Link>
              </div>
            </div>
          )}

          <div className="flex items-center justify-between">
            <div>
              <h1 className="text-3xl font-semibold">{order.order_number}</h1>
              {customer && (
                <p className="text-muted-foreground mt-1 inline-flex items-center gap-1.5">
                  For {customer.name}
                  {order.is_ninox_origin && <NinoxBadge className="h-auto px-1.5 py-0.5 text-xs" />}
                </p>
              )}
            </div>
            <div className="flex items-center gap-3">
              <Badge
                className={`text-sm ${depositSatisfied ? 'bg-green-100 text-green-700' : 'bg-slate-100 text-slate-600'}`}
              >
                Deposit paid
              </Badge>
              <Badge
                className={`text-sm ${paidInFullSatisfied ? 'bg-green-100 text-green-700' : 'bg-slate-100 text-slate-600'}`}
              >
                Paid in full
              </Badge>
              {order.fulfillment_method === 'COLLECTION' && (
                <Badge variant="secondary" className="text-sm">
                  Collection
                </Badge>
              )}
              <Button variant="outline" onClick={handleDownloadPdf}>
                <Eye className="h-4 w-4 mr-2" />
                Download PDF
              </Button>
              <Button
                onClick={() => setSendEmailDialogOpen(true)}
                disabled={!customer}
              >
                <Mail className="h-4 w-4 mr-2" />
                Send Order
              </Button>
              {!order.parent_order_id && (
                <Button
                  variant="outline"
                  onClick={() => setAddExtraItemsOpen(true)}
                >
                  <Plus className="h-4 w-4 mr-2" />
                  Add extra items
                </Button>
              )}
              {order.quote_id && (
                <Button variant="outline" asChild>
                  <Link href={`/quotes/${order.quote_id}`}>
                    <ExternalLink className="h-4 w-4 mr-2" />
                    View quote
                  </Link>
                </Button>
              )}
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button type="button" variant="ghost" size="sm" disabled={deleteLoading}>
                    More
                    <ChevronDown className="h-4 w-4 ml-2" />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end">
                  <DropdownMenuItem
                    onClick={handleDeleteOrder}
                    disabled={deleteLoading}
                    className="text-destructive focus:text-destructive"
                  >
                    <Trash2 className="h-4 w-4 mr-2" />
                    {deleteLoading ? 'Removing…' : 'Remove order'}
                  </DropdownMenuItem>
                </DropdownMenuContent>
              </DropdownMenu>
            </div>
          </div>
        </div>

        <div className="grid gap-6 lg:grid-cols-3">
          <div className="lg:col-span-2 space-y-6">
            {/* Order Items - Combined view for parents with add-ons, simple view otherwise */}
            {order.addon_orders && order.addon_orders.length > 0 ? (
              <>
                {/* Combined View Header */}
                <Card>
                  <CardHeader>
                    <CardTitle>Combined Order Total</CardTitle>
                  </CardHeader>
                  <CardContent className="space-y-2">
                    <div className="flex justify-between text-sm">
                      <span className="text-muted-foreground">Combined Subtotal:</span>
                      <span className="font-medium">{formatCurrency(order.combined_subtotal || 0, order.currency)}</span>
                    </div>
                    {order.combined_discount_total && Number(order.combined_discount_total) > 0 && (
                      <div className="flex justify-between text-sm text-destructive">
                        <span>Combined Discount:</span>
                        <span>-{formatCurrency(order.combined_discount_total, order.currency)}</span>
                      </div>
                    )}
                    <div className="flex justify-between font-semibold text-lg pt-2 border-t">
                      <span>Combined Total:</span>
                      <span>{formatCurrency(order.combined_total_amount || 0, order.currency)}</span>
                    </div>
                  </CardContent>
                </Card>

                {/* Original Order Items */}
                <Card>
                  <CardHeader>
                    <div className="flex items-center justify-between">
                      <CardTitle>Original Order</CardTitle>
                      <Badge variant="secondary">Parent</Badge>
                    </div>
                  </CardHeader>
                  <CardContent>
                    <div className="overflow-x-auto">
                      <table className="w-full">
                        <thead>
                          <tr className="border-b">
                            <th className="text-left py-2 px-3">Description</th>
                            <th className="text-right py-2 px-3">Quantity</th>
                            <th className="text-right py-2 px-3">Unit Price</th>
                            <th className="text-right py-2 px-3">Line Total</th>
                          </tr>
                        </thead>
                        <tbody>
                          {order.items && order.items.length > 0 ? (
                            order.items
                              .sort((a, b) => (a.sort_order ?? 0) - (b.sort_order ?? 0))
                              .map((item: OrderItem) => (
                                <tr key={item.id} className="border-b">
                                  <td className="py-2 px-3">{item.description}</td>
                                  <td className="text-right py-2 px-3">{Number(item.quantity).toFixed(2)}</td>
                                  <td className="text-right py-2 px-3">{formatCurrency(item.unit_price, order.currency)}</td>
                                  <td className="text-right py-2 px-3 font-medium">
                                    {formatCurrency(item.final_line_total, order.currency)}
                                  </td>
                                </tr>
                              ))
                          ) : (
                            <tr>
                              <td colSpan={4} className="text-center py-4 text-muted-foreground">
                                No items
                              </td>
                            </tr>
                          )}
                        </tbody>
                      </table>
                    </div>
                    <div className="border-t pt-4 mt-4 space-y-2">
                      <div className="flex justify-between">
                        <span className="text-muted-foreground">Subtotal:</span>
                        <span className="font-medium">{formatCurrency(order.subtotal, order.currency)}</span>
                      </div>
                      {Number(order.discount_total) > 0 && (
                        <div className="flex justify-between text-destructive">
                          <span>Discount:</span>
                          <span>-{formatCurrency(order.discount_total, order.currency)}</span>
                        </div>
                      )}
                      <div className="flex justify-between font-semibold text-lg">
                        <span>Total:</span>
                        <span>{formatCurrency(order.total_amount, order.currency)}</span>
                      </div>
                    </div>
                  </CardContent>
                </Card>

                {/* Add-on Orders */}
                {order.addon_orders.map((addon) => (
                  <Card key={addon.id}>
                    <CardHeader>
                      <div className="flex items-center justify-between">
                        <div>
                          <div className="flex items-center gap-2">
                            <CardTitle>
                              <Link
                                href={`/orders/${addon.id}`}
                                className="hover:underline"
                              >
                                {addon.order_number}
                              </Link>
                            </CardTitle>
                            <Badge variant="outline" className="text-xs bg-blue-50 text-blue-700 border-blue-200">
                              Add-on
                            </Badge>
                          </div>
                          <p className="text-sm text-muted-foreground mt-1">
                            Added {formatDateTime(addon.created_at)}
                          </p>
                        </div>
                      </div>
                    </CardHeader>
                    <CardContent>
                      <div className="overflow-x-auto">
                        <table className="w-full">
                          <thead>
                            <tr className="border-b">
                              <th className="text-left py-2 px-3">Description</th>
                              <th className="text-right py-2 px-3">Quantity</th>
                              <th className="text-right py-2 px-3">Unit Price</th>
                              <th className="text-right py-2 px-3">Line Total</th>
                            </tr>
                          </thead>
                          <tbody>
                            {addon.items && addon.items.length > 0 ? (
                              addon.items
                                .sort((a, b) => (a.sort_order ?? 0) - (b.sort_order ?? 0))
                                .map((item: OrderItem) => (
                                  <tr key={item.id} className="border-b">
                                    <td className="py-2 px-3">{item.description}</td>
                                    <td className="text-right py-2 px-3">{Number(item.quantity).toFixed(2)}</td>
                                    <td className="text-right py-2 px-3">{formatCurrency(item.unit_price, order.currency)}</td>
                                    <td className="text-right py-2 px-3 font-medium">
                                      {formatCurrency(item.final_line_total, order.currency)}
                                    </td>
                                  </tr>
                                ))
                            ) : (
                              <tr>
                                <td colSpan={4} className="text-center py-4 text-muted-foreground">
                                  No items
                                </td>
                              </tr>
                            )}
                          </tbody>
                        </table>
                      </div>
                      <div className="border-t pt-4 mt-4 space-y-2">
                        <div className="flex justify-between">
                          <span className="text-muted-foreground">Subtotal:</span>
                          <span className="font-medium">{formatCurrency(addon.subtotal, order.currency)}</span>
                        </div>
                        <div className="flex justify-between font-semibold text-lg">
                          <span>Total:</span>
                          <span>{formatCurrency(addon.total_amount, order.currency)}</span>
                        </div>
                        <div className="grid gap-2 pt-2 border-t text-sm">
                          <div className="flex justify-between">
                            <span className="text-muted-foreground">Deposit (inc VAT):</span>
                            <span>{formatCurrency(addon.deposit_amount, order.currency)}</span>
                          </div>
                          <div className="flex justify-between">
                            <span className="text-muted-foreground">Balance due (inc VAT):</span>
                            <span>{formatCurrency(addon.balance_amount, order.currency)}</span>
                          </div>
                          <div className="flex gap-2 pt-2">
                            {addon.deposit_paid && (
                              <Badge variant="default" className="text-xs bg-green-100 text-green-700">
                                Deposit paid
                              </Badge>
                            )}
                            {addon.paid_in_full && (
                              <Badge variant="default" className="text-xs bg-green-100 text-green-700">
                                Paid in full
                              </Badge>
                            )}
                            {addon.installation_booked && (
                              <Badge variant="outline" className="text-xs">
                                Installation booked
                              </Badge>
                            )}
                            {addon.installation_completed && (
                              <Badge variant="default" className="text-xs">
                                Installation completed
                              </Badge>
                            )}
                          </div>
                        </div>
                      </div>
                    </CardContent>
                  </Card>
                ))}
              </>
            ) : (
              /* Simple Items View */
              <Card>
                <CardHeader>
                  <CardTitle>Order Items</CardTitle>
                </CardHeader>
                <CardContent>
                  <div className="overflow-x-auto">
                    <table className="w-full">
                      <thead>
                        <tr className="border-b">
                          <th className="text-left py-2 px-3">Description</th>
                          <th className="text-right py-2 px-3">Quantity</th>
                          <th className="text-right py-2 px-3">Unit Price</th>
                          <th className="text-right py-2 px-3">Line Total</th>
                        </tr>
                      </thead>
                      <tbody>
                        {order.items && order.items.length > 0 ? (
                          order.items
                            .sort((a, b) => (a.sort_order ?? 0) - (b.sort_order ?? 0))
                            .map((item: OrderItem) => (
                              <tr key={item.id} className="border-b">
                                <td className="py-2 px-3">{item.description}</td>
                                <td className="text-right py-2 px-3">{Number(item.quantity).toFixed(2)}</td>
                                <td className="text-right py-2 px-3">{formatCurrency(item.unit_price, order.currency)}</td>
                                <td className="text-right py-2 px-3 font-medium">
                                  {formatCurrency(item.final_line_total, order.currency)}
                                </td>
                              </tr>
                            ))
                        ) : (
                          <tr>
                            <td colSpan={4} className="text-center py-4 text-muted-foreground">
                              No items
                            </td>
                          </tr>
                        )}
                      </tbody>
                    </table>
                  </div>
                  <div className="border-t pt-4 mt-4 space-y-2">
                    <div className="flex justify-between">
                      <span className="text-muted-foreground">Subtotal:</span>
                      <span className="font-medium">{formatCurrency(order.subtotal, order.currency)}</span>
                    </div>
                    {Number(order.discount_total) > 0 && (
                      <div className="flex justify-between text-destructive">
                        <span>Discount:</span>
                        <span>-{formatCurrency(order.discount_total, order.currency)}</span>
                      </div>
                    )}
                    <div className="flex justify-between font-semibold text-lg">
                      <span>Total:</span>
                      <span>{formatCurrency(order.total_amount, order.currency)}</span>
                    </div>
                  </div>
                </CardContent>
              </Card>
            )}

            {/* Payment Status */}
            <Card>
              <CardHeader>
                <CardTitle>Payment Status</CardTitle>
              </CardHeader>
              <CardContent className="space-y-4">
                <div className="grid gap-4 sm:grid-cols-2">
                  <div>
                    <div className="text-xs text-muted-foreground uppercase tracking-wide mb-1">Deposit (inc VAT)</div>
                    <div className="font-medium">{formatCurrency(order.deposit_amount, order.currency)}</div>
                  </div>
                  <div>
                    <div className="text-xs text-muted-foreground uppercase tracking-wide mb-1">Balance due (inc VAT)</div>
                    <div className="font-medium">{formatCurrency(order.balance_amount, order.currency)}</div>
                  </div>
                </div>
                {customer && (
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    className="w-full sm:w-auto"
                    onClick={() => setSendPaymentLinkOpen(true)}
                  >
                    <CreditCard className="h-4 w-4 mr-2" />
                    Send Payment link
                  </Button>
                )}
                <div className="flex flex-wrap gap-2 pt-2">
                  {(['deposit_paid', 'paid_in_full'] as const).map((key) => {
                    const checked = key === 'deposit_paid' ? depositSatisfied : paidInFullSatisfied;
                    return (
                    <Button
                      key={key}
                      variant={checked ? 'default' : 'outline'}
                      size="sm"
                      onClick={() => toggleStatus(key)}
                      disabled={updating === key}
                    >
                      {checked ? (
                        <CheckCircle className="h-4 w-4 mr-1" />
                      ) : (
                        <Circle className="h-4 w-4 mr-1 opacity-50" />
                      )}
                      {key.replace(/_/g, ' ')}
                    </Button>
                    );
                  })}
                </div>
              </CardContent>
            </Card>

            {/* Installation Status */}
            <Card>
              <CardHeader>
                <CardTitle>Installation</CardTitle>
              </CardHeader>
              <CardContent>
                <div className="flex flex-wrap gap-2">
                  {(['installation_booked', 'installation_completed'] as const).map((key) => (
                    <Button
                      key={key}
                      variant={order[key] ? 'default' : 'outline'}
                      size="sm"
                      onClick={() => toggleStatus(key)}
                      disabled={updating === key}
                    >
                      {order[key] ? (
                        <CheckCircle className="h-4 w-4 mr-1" />
                      ) : (
                        <Circle className="h-4 w-4 mr-1 opacity-50" />
                      )}
                      {key.replace('installation_', '')}
                    </Button>
                  ))}
                </div>
                {(order.installation_scheduled_at || order.installation_scheduled_end_at) && (
                  <p className="mt-3 text-sm text-muted-foreground">
                    Booked install
                    {order.installation_scheduled_at
                      ? `: ${formatDateTime(order.installation_scheduled_at)}`
                      : ''}
                    {order.installation_scheduled_end_at
                      ? ` – ${formatDateTime(order.installation_scheduled_end_at)}`
                      : ''}
                  </p>
                )}
                {order.installation_completed_at && (
                  <p className="mt-1 text-sm text-muted-foreground">
                    Completed: {formatDateTime(order.installation_completed_at)}
                  </p>
                )}
                <div className="mt-4 pt-4 border-t space-y-2">
                  <Label className="block">Delivery location for works order</Label>
                  <div className="flex items-center gap-2">
                    <input
                      type="checkbox"
                      id="order-use-alt-delivery"
                      checked={useAlternateDeliveryAddressDraft}
                      onChange={(e) => setUseAlternateDeliveryAddressDraft(e.target.checked)}
                      className="h-4 w-4 rounded border-gray-300"
                    />
                    <Label htmlFor="order-use-alt-delivery" className="font-normal cursor-pointer">
                      Use a different delivery location (sent to production)
                    </Label>
                  </div>
                  {useAlternateDeliveryAddressDraft && (
                    <div className="grid gap-2 sm:grid-cols-2 rounded-md border p-3">
                      <Input value={deliveryAddressLine1Draft} onChange={(e) => setDeliveryAddressLine1Draft(e.target.value)} placeholder="Delivery address line 1" className="sm:col-span-2" />
                      <Input value={deliveryAddressLine2Draft} onChange={(e) => setDeliveryAddressLine2Draft(e.target.value)} placeholder="Delivery address line 2" className="sm:col-span-2" />
                      <Input value={deliveryCityDraft} onChange={(e) => setDeliveryCityDraft(e.target.value)} placeholder="City" />
                      <Input value={deliveryCountyDraft} onChange={(e) => setDeliveryCountyDraft(e.target.value)} placeholder="County" />
                      <Input value={deliveryPostcodeDraft} onChange={(e) => setDeliveryPostcodeDraft(e.target.value)} placeholder="Postcode" />
                      <Input value={deliveryCountryDraft} onChange={(e) => setDeliveryCountryDraft(e.target.value)} placeholder="Country" />
                      <Input
                        value={deliveryWhat3WordsDraft}
                        onChange={(e) => setDeliveryWhat3WordsDraft(e.target.value)}
                        placeholder="What3Words (e.g. filled.table.chair)"
                        className="sm:col-span-2"
                      />
                      <Textarea value={deliveryLocationNotesDraft} onChange={(e) => setDeliveryLocationNotesDraft(e.target.value)} placeholder="Delivery location notes" className="sm:col-span-2" rows={3} />
                    </div>
                  )}
                </div>
                <div className="mt-4 pt-4 border-t space-y-2">
                  <Label htmlFor="order-production-notes">Notes for production</Label>
                  <p className="text-sm text-muted-foreground">
                    Copied from the quote when the order was created. Edit here before sending to production; these
                    notes are included in the work order payload.
                  </p>
                  <Textarea
                    id="order-production-notes"
                    value={notesDraft}
                    onChange={(e) => setNotesDraft(e.target.value)}
                    placeholder="e.g. site constraints, colour choices, special instructions…"
                    rows={4}
                    className="resize-y min-h-[88px]"
                  />
                  <Button
                    type="button"
                    variant="secondary"
                    size="sm"
                    onClick={handleSaveOrderNotes}
                    disabled={
                      savingNotes ||
                      (
                        notesDraft === (order.notes ?? '') &&
                        useAlternateDeliveryAddressDraft === (order.use_alternate_delivery_address ?? false) &&
                        deliveryAddressLine1Draft === (order.delivery_address_line1 ?? '') &&
                        deliveryAddressLine2Draft === (order.delivery_address_line2 ?? '') &&
                        deliveryCityDraft === (order.delivery_city ?? '') &&
                        deliveryCountyDraft === (order.delivery_county ?? '') &&
                        deliveryPostcodeDraft === (order.delivery_postcode ?? '') &&
                        deliveryCountryDraft === (order.delivery_country ?? 'United Kingdom') &&
                        deliveryLocationNotesDraft === (order.delivery_location_notes ?? '') &&
                        deliveryWhat3WordsDraft === (order.delivery_what3words ?? '')
                      )
                    }
                  >
                    {savingNotes ? 'Saving...' : 'Save production details'}
                  </Button>
                </div>
                <div className="mt-4 pt-4 border-t space-y-2">
                  {!canSendToProduction && (
                    <p className="text-sm text-muted-foreground">
                      {!depositSatisfied && (
                        <span>Mark deposit paid or paid in full before sending to production. </span>
                      )}
                      {!addressComplete && (
                        <span>
                          {order.use_alternate_delivery_address
                            ? 'Delivery location must have address line 1, city, and postcode.'
                            : 'Customer must have address line 1, city, and postcode.'}
                          {order.customer_id ? (
                            <>
                              {' '}
                              <Link
                                href={`/customers/${order.customer_id}`}
                                className="text-primary underline underline-offset-2"
                              >
                                Edit customer
                              </Link>
                            </>
                          ) : null}
                        </span>
                      )}
                    </p>
                  )}
                  <div className="flex items-center gap-3 flex-wrap">
                    <Button
                      variant="outline"
                      size="sm"
                      onClick={handleSendToProduction}
                      disabled={sendingToProduction || !canSendToProduction}
                    >
                      <Send className="h-4 w-4 mr-1" />
                      {sendingToProduction ? 'Sending...' : 'Send to production'}
                    </Button>
                    {order.sent_to_production_at && (
                      <p className="text-sm text-muted-foreground">
                        {order.sent_to_production_by_name
                          ? `Sent to production by ${order.sent_to_production_by_name} on ${formatDateTime(order.sent_to_production_at)}`
                          : `Sent to production on ${formatDateTime(order.sent_to_production_at)}`}
                      </p>
                    )}
                  </div>
                </div>
              </CardContent>
            </Card>

            {order.installation_completed ? (
              <Card>
                <CardHeader>
                  <CardTitle>Review requests</CardTitle>
                  <p className="text-sm text-muted-foreground">
                    Ask the customer for a Google, Facebook, or Trustpilot review after installation.
                  </p>
                </CardHeader>
                <CardContent>
                  <ReviewRequestSection
                    companySettings={companySettings}
                    installationCompleted={order.installation_completed}
                    installationCompletedAt={order.installation_completed_at}
                    reviewRequestCustomerSentAt={order.review_request_customer_sent_at}
                    reviewRequestCustomerChannel={order.review_request_customer_channel}
                    reviewHubUrl={order.review_hub_url}
                    isReturningCustomer={order.is_returning_customer_for_review}
                    onSendReviewRequest={handleSendReviewRequest}
                  />
                  <PrizeDrawStaffPanel
                    entry={order.prize_draw_entry}
                    prizeDrawEnabled={companySettings?.review_prize_draw_enabled}
                    onUpdated={fetchOrder}
                  />
                </CardContent>
              </Card>
            ) : null}

            {/* Plans & Documents */}
            <FilesCard context="order" id={orderId} />

            {/* Access Sheet */}
            <Card>
              <CardHeader>
                <CardTitle>Access Sheet</CardTitle>
                <p className="text-sm text-muted-foreground">
                  Customer fills in access details via link. Send link to customer to complete.
                </p>
              </CardHeader>
              <CardContent className="space-y-3">
                {!order.access_sheet ? (
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={handleSendAccessSheet}
                    disabled={sendingAccessSheet}
                  >
                    <Link2 className="h-4 w-4 mr-1" />
                    {sendingAccessSheet ? 'Creating...' : 'Send Access Sheet'}
                  </Button>
                ) : order.access_sheet.completed ? (
                  <div className="space-y-4">
                    <div className="flex items-center justify-between gap-2 flex-wrap">
                      <div className="flex items-center gap-2 text-sm text-muted-foreground">
                        <CheckCircle className="h-4 w-4 text-green-600" />
                        Completed{' '}
                        {order.access_sheet.completed_at &&
                          formatDateTime(order.access_sheet.completed_at)}
                      </div>
                      <Button
                        variant="outline"
                        size="sm"
                        onClick={handleUndoAccessSheet}
                        disabled={undoingAccessSheet}
                      >
                        <Undo2 className="h-4 w-4 mr-1" />
                        {undoingAccessSheet ? 'Undoing...' : 'Undo'}
                      </Button>
                    </div>
                    {order.access_sheet.answers && Object.keys(order.access_sheet.answers).length > 0 && (
                      <div className="border rounded-md divide-y text-sm">
                        {Object.entries(order.access_sheet.answers)
                          .filter(([, v]) => v != null && v !== '')
                          .map(([key, value]) => (
                            <div
                              key={key}
                              className="flex flex-col sm:flex-row sm:items-start gap-1 px-3 py-2"
                            >
                              <span className="font-medium text-muted-foreground min-w-[180px]">
                                {formatAnswerKey(key)}:
                              </span>
                              <span>
                                {key === 'ground_type'
                                  ? GROUND_TYPE_LABELS[value as string] || value
                                  : value}
                              </span>
                            </div>
                          ))}
                      </div>
                    )}
                  </div>
                ) : (
                  <div className="space-y-2">
                    <p className="text-sm text-muted-foreground">Link sent – awaiting customer completion</p>
                    <div className="flex flex-wrap gap-2">
                      <Button
                        variant="outline"
                        size="sm"
                        onClick={handleCopyAccessSheetLink}
                      >
                        <Copy className="h-4 w-4 mr-1" />
                        Copy link
                      </Button>
                      <Button
                        variant="outline"
                        size="sm"
                        asChild
                      >
                        <a
                          href={order.access_sheet.access_sheet_url ?? '#'}
                          target="_blank"
                          rel="noopener noreferrer"
                        >
                          <ExternalLink className="h-4 w-4 mr-1" />
                          Open form
                        </a>
                      </Button>
                      <Button
                        variant="outline"
                        size="sm"
                        onClick={handleUndoAccessSheet}
                        disabled={undoingAccessSheet}
                      >
                        <Undo2 className="h-4 w-4 mr-1" />
                        {undoingAccessSheet ? 'Undoing...' : 'Undo'}
                      </Button>
                    </div>
                  </div>
                )}
              </CardContent>
            </Card>

            {/* Invoices */}
            <Card>
              <CardHeader>
                <CardTitle>Invoices</CardTitle>
              </CardHeader>
              <CardContent className="space-y-3">
                <p className="text-sm text-muted-foreground">
                  {order.invoice_number
                    ? `Invoice ${order.invoice_number}`
                    : 'Mark deposit or paid in full to generate an invoice.'}
                </p>
                <div className="flex flex-wrap gap-2">
                  <DropdownMenu>
                    <DropdownMenuTrigger asChild>
                      <Button
                        variant="outline"
                        size="sm"
                        disabled={!order.invoice_number || !depositSatisfied}
                      >
                        <FileDown className="h-4 w-4 mr-1" />
                        Deposit Invoice
                        <ChevronDown className="h-4 w-4 ml-1" />
                      </Button>
                    </DropdownMenuTrigger>
                    <DropdownMenuContent align="start">
                      <DropdownMenuItem onClick={handleDepositInvoice}>
                        <FileDown className="h-4 w-4 mr-2" />
                        Download
                      </DropdownMenuItem>
                      <DropdownMenuItem
                        onClick={handleAttachDepositInvoiceToEmail}
                        disabled={!customer}
                      >
                        <Mail className="h-4 w-4 mr-2" />
                        Attach to new email
                      </DropdownMenuItem>
                    </DropdownMenuContent>
                  </DropdownMenu>
                  <DropdownMenu>
                    <DropdownMenuTrigger asChild>
                      <Button
                        variant="outline"
                        size="sm"
                        disabled={!order.invoice_number || !paidInFullSatisfied}
                      >
                        <FileDown className="h-4 w-4 mr-1" />
                        Paid in Full Invoice
                        <ChevronDown className="h-4 w-4 ml-1" />
                      </Button>
                    </DropdownMenuTrigger>
                    <DropdownMenuContent align="start">
                      <DropdownMenuItem onClick={handlePaidInFullInvoice}>
                        <FileDown className="h-4 w-4 mr-2" />
                        Download
                      </DropdownMenuItem>
                      <DropdownMenuItem
                        onClick={handleAttachPaidInFullInvoiceToEmail}
                        disabled={!customer}
                      >
                        <Mail className="h-4 w-4 mr-2" />
                        Attach to new email
                      </DropdownMenuItem>
                    </DropdownMenuContent>
                  </DropdownMenu>
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={handlePushToXero}
                    disabled={!order.invoice_number || pushingXero}
                  >
                    <Upload className="h-4 w-4 mr-1" />
                    {order.xero_invoice_id ? 'In XERO' : 'Push to XERO'}
                  </Button>
                </div>
              </CardContent>
            </Card>
          </div>

          {/* Sidebar */}
          <div className="space-y-6">
            <Card>
              <CardHeader>
                <CardTitle>Order Details</CardTitle>
              </CardHeader>
              <CardContent className="space-y-3">
                <div>
                  <div className="text-xs text-muted-foreground uppercase tracking-wide mb-1">Order number</div>
                  <div className="font-medium">{order.order_number}</div>
                </div>
                {order.invoice_number && (
                  <div>
                    <div className="text-xs text-muted-foreground uppercase tracking-wide mb-1">Invoice number</div>
                    <div className="font-medium">{order.invoice_number}</div>
                  </div>
                )}
                <div>
                  <div className="text-xs text-muted-foreground uppercase tracking-wide mb-1">Created</div>
                  <div className="text-sm">{formatDateTime(order.created_at)}</div>
                </div>
              </CardContent>
            </Card>

            {customer && (
              <Card>
                <CardHeader>
                  <CardTitle>Customer</CardTitle>
                </CardHeader>
                <CardContent>
                  <div className="space-y-2">
                    <div>
                      <div className="text-xs text-muted-foreground uppercase tracking-wide mb-1">Name</div>
                      <div className="font-medium">{customer.name}</div>
                      {order.is_ninox_origin && <NinoxBadge className="mt-2" />}
                    </div>
                    {customer.email && (
                      <div>
                        <div className="text-xs text-muted-foreground uppercase tracking-wide mb-1">Email</div>
                        <div className="text-sm">{customer.email}</div>
                      </div>
                    )}
                    {customer.phone && (
                      <div>
                        <div className="text-xs text-muted-foreground uppercase tracking-wide mb-1">Phone</div>
                        <div className="text-sm">{customer.phone}</div>
                      </div>
                    )}
                    <Button
                      variant="outline"
                      className="w-full mt-4"
                      onClick={() => router.push(`/customers/${customer.id}`)}
                    >
                      View Customer Profile
                    </Button>
                  </div>
                </CardContent>
              </Card>
            )}
          </div>
        </div>
      </main>

      {customer && (
        <ComposeEmailDialog
          open={composeEmailOpen}
          onOpenChange={(open) => {
            setComposeEmailOpen(open);
            if (!open) {
              setComposeEmailInitialAttachments([]);
              setComposeEmailInitialSubject('');
            }
          }}
          customer={customer}
          initialAttachments={composeEmailInitialAttachments}
          initialSubject={composeEmailInitialSubject}
        />
      )}
      {customer && order.quote_id && (
        <SendQuoteEmailDialog
          open={sendEmailDialogOpen}
          onOpenChange={setSendEmailDialogOpen}
          quoteId={order.quote_id}
          customer={customer}
          onSuccess={fetchOrder}
          variant="order"
        />
      )}
      {customer && order && (
        <SendPaymentLinkDialog
          open={sendPaymentLinkOpen}
          onOpenChange={setSendPaymentLinkOpen}
          order={order}
          customer={customer}
          onSuccess={fetchOrder}
        />
      )}
      {order && (
        <SendReviewRequestDialog
          open={sendReviewRequestOpen}
          onOpenChange={setSendReviewRequestOpen}
          orderId={orderId}
          orderNumber={order.order_number}
          customer={customer}
          isReturningCustomer={order.is_returning_customer_for_review}
          freeGiftTitle={companySettings?.review_free_gift_title}
          returningGiftEnabled={companySettings?.review_returning_customer_enabled}
          onSuccess={fetchOrder}
        />
      )}
      {order && !order.parent_order_id && (
        <AddExtraItemsDialog
          open={addExtraItemsOpen}
          onOpenChange={setAddExtraItemsOpen}
          orderId={orderId}
          orderCurrency={order.currency}
          onSuccess={fetchOrder}
        />
      )}
    </div>
  );
}
