'use client';

import { useState, useEffect } from 'react';
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { getProducts, createAddonOrder } from '@/lib/api';
import { Product } from '@/lib/types';
import { toast } from 'sonner';
import { Plus, Trash2 } from 'lucide-react';

interface AddExtraItemsDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  orderId: number;
  orderCurrency: string;
  onSuccess: () => void;
}

interface AddonItemForm {
  product_id?: number;
  description: string;
  quantity: number;
  unit_price: number;
  discount_percent: number;
}

function formatCurrency(amount: number, currency: string = 'GBP'): string {
  return new Intl.NumberFormat('en-GB', {
    style: 'currency',
    currency,
    minimumFractionDigits: 2,
  }).format(amount);
}

export default function AddExtraItemsDialog({
  open,
  onOpenChange,
  orderId,
  orderCurrency,
  onSuccess,
}: AddExtraItemsDialogProps) {
  const [loading, setLoading] = useState(false);
  const [products, setProducts] = useState<Product[]>([]);
  const [items, setItems] = useState<AddonItemForm[]>([
    {
      description: '',
      quantity: 1,
      unit_price: 0,
      discount_percent: 0,
    },
  ]);

  useEffect(() => {
    if (open) {
      fetchProducts();
    }
  }, [open]);

  const fetchProducts = async () => {
    try {
      const response = await getProducts();
      setProducts(response);
    } catch (error) {
      console.error('Failed to load products:', error);
      toast.error('Failed to load products');
    }
  };

  const addItem = () => {
    setItems([
      ...items,
      {
        description: '',
        quantity: 1,
        unit_price: 0,
        discount_percent: 0,
      },
    ]);
  };

  const removeItem = (index: number) => {
    if (items.length === 1) {
      toast.error('Must have at least one item');
      return;
    }
    setItems(items.filter((_, i) => i !== index));
  };

  const updateItem = (index: number, field: keyof AddonItemForm, value: any) => {
    const newItems = [...items];
    if (field === 'product_id') {
      const productId = value === 'custom' ? undefined : parseInt(value);
      newItems[index].product_id = productId;
      
      if (productId) {
        const product = products.find((p) => p.id === productId);
        if (product) {
          newItems[index].description = product.name;
          newItems[index].unit_price = Number(product.base_price);
        }
      }
    } else if (field === 'description') {
      newItems[index].description = value;
    } else if (field === 'quantity') {
      newItems[index].quantity = value;
    } else if (field === 'unit_price') {
      newItems[index].unit_price = value;
    } else if (field === 'discount_percent') {
      newItems[index].discount_percent = value;
    }
    setItems(newItems);
  };

  const calculateLineTotal = (item: AddonItemForm): number => {
    const lineTotal = item.quantity * item.unit_price;
    const discountAmount = lineTotal * (item.discount_percent / 100);
    return lineTotal - discountAmount;
  };

  const calculateSubtotal = (): number => {
    return items.reduce((sum, item) => sum + calculateLineTotal(item), 0);
  };

  const handleSubmit = async () => {
    // Validate
    for (const item of items) {
      if (!item.description.trim()) {
        toast.error('All items must have a description');
        return;
      }
      if (item.quantity <= 0) {
        toast.error('All items must have a positive quantity');
        return;
      }
    }

    setLoading(true);
    try {
      await createAddonOrder(orderId, {
        items: items.map((item) => ({
          product_id: item.product_id,
          description: item.description,
          quantity: item.quantity,
          unit_price: item.unit_price,
          discount_percent: item.discount_percent,
        })),
      });
      
      toast.success('Add-on order created successfully');
      onOpenChange(false);
      
      // Reset form
      setItems([
        {
          description: '',
          quantity: 1,
          unit_price: 0,
          discount_percent: 0,
        },
      ]);
      
      onSuccess();
    } catch (error: any) {
      toast.error(error.response?.data?.detail || error.message || 'Failed to create add-on order');
    } finally {
      setLoading(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-4xl max-h-[90vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>Add Extra Items</DialogTitle>
          <DialogDescription>
            Create an add-on order with extra items for this customer. The add-on will get its own order number and
            will be linked to the original order.
          </DialogDescription>
        </DialogHeader>

        <div className="space-y-4 mt-4">
          {items.map((item, index) => (
            <div key={index} className="p-4 border rounded-md space-y-4">
              <div className="flex items-center justify-between mb-2">
                <span className="text-sm font-medium">Item {index + 1}</span>
                {items.length > 1 && (
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    onClick={() => removeItem(index)}
                  >
                    <Trash2 className="h-4 w-4" />
                  </Button>
                )}
              </div>

              <div className="grid grid-cols-2 gap-4">
                <div className="space-y-2">
                  <Label>Product (optional)</Label>
                  <Select
                    value={item.product_id?.toString() || 'custom'}
                    onValueChange={(value) => updateItem(index, 'product_id', value)}
                  >
                    <SelectTrigger>
                      <SelectValue placeholder="Select product or enter custom" />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="custom">Custom Item</SelectItem>
                      {[...products]
                        .sort((a, b) => a.name.localeCompare(b.name))
                        .map((product) => (
                          <SelectItem key={product.id} value={product.id.toString()}>
                            {product.name} - £{Number(product.base_price).toFixed(2)}
                          </SelectItem>
                        ))}
                    </SelectContent>
                  </Select>
                </div>

                <div className="space-y-2">
                  <Label>
                    Description <span className="text-destructive">*</span>
                  </Label>
                  <Input
                    value={item.description}
                    onChange={(e) => updateItem(index, 'description', e.target.value)}
                    placeholder="Item description"
                    required
                  />
                </div>

                <div className="space-y-2">
                  <Label>
                    Quantity <span className="text-destructive">*</span>
                  </Label>
                  <Input
                    type="number"
                    step="0.01"
                    min="0.01"
                    value={item.quantity}
                    onChange={(e) => updateItem(index, 'quantity', parseFloat(e.target.value) || 0)}
                    required
                  />
                </div>

                <div className="space-y-2">
                  <Label>
                    Unit Price <span className="text-destructive">*</span>
                  </Label>
                  <Input
                    type="number"
                    step="0.01"
                    min="0"
                    value={item.unit_price}
                    onChange={(e) => updateItem(index, 'unit_price', parseFloat(e.target.value) || 0)}
                    required
                  />
                </div>

                <div className="space-y-2">
                  <Label>Discount %</Label>
                  <Input
                    type="number"
                    step="0.01"
                    min="0"
                    max="100"
                    value={item.discount_percent}
                    onChange={(e) => updateItem(index, 'discount_percent', parseFloat(e.target.value) || 0)}
                  />
                </div>

                <div className="space-y-2">
                  <Label>Line Total</Label>
                  <div className="text-lg font-semibold pt-2">
                    {formatCurrency(calculateLineTotal(item), orderCurrency)}
                  </div>
                </div>
              </div>
            </div>
          ))}

          <Button type="button" variant="outline" onClick={addItem} className="w-full">
            <Plus className="h-4 w-4 mr-2" />
            Add Another Item
          </Button>

          <div className="border-t pt-4 space-y-2">
            <div className="flex justify-between items-center text-lg font-semibold">
              <span>Subtotal (Ex VAT):</span>
              <span>{formatCurrency(calculateSubtotal(), orderCurrency)}</span>
            </div>
            <div className="text-sm text-muted-foreground">
              VAT will be calculated at the standard rate when the add-on order is created.
            </div>
          </div>
        </div>

        <div className="flex justify-end gap-2 mt-6">
          <Button
            type="button"
            variant="outline"
            onClick={() => onOpenChange(false)}
            disabled={loading}
          >
            Cancel
          </Button>
          <Button onClick={handleSubmit} disabled={loading}>
            {loading ? 'Creating...' : 'Create Add-on Order'}
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}
