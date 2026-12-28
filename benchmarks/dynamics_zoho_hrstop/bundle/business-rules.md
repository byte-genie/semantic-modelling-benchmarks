# Business Definitions & Governance Rules

## 1. Customer / Account
A unique corporate client across ERP and CRM systems, matched by their shared account number. Standard commercial and financial reporting includes only active customer accounts and excludes inactive or archived accounts.

## 2. Sales Pipeline
All open sales opportunities and deals that have not yet been closed as won or lost.
- **Unweighted Pipeline**: The total estimated deal value across all open opportunities and deals.
- **Weighted Pipeline**: Each open opportunity or deal's estimated value multiplied by its closing probability percentage.

## 3. Sales / Bookings
Total confirmed customer commitments from submitted, fulfilled, or invoiced sales orders and closed-won deals. Cancelled orders and open or lost deals are excluded from bookings.

## 4. Billing
Total gross invoiced amount billed to customers (including tax and after discounts) across all issued, non-voided and non-cancelled customer invoices.

## 5. Revenue
Earned, recognized net revenue (excluding tax) from posted and paid customer invoices, plus monthly recognized revenue from active service contracts.

## 6. Cost
Total direct cost of goods and services delivered (product cost of goods sold on customer invoices and sales orders, plus monthly service delivery costs on active contracts), alongside employee payroll gross earnings for workforce and departmental operating cost analysis.

## 7. Gross Margin
Recognized revenue minus direct cost of goods and services sold:
- **Gross Margin Amount**: Recognized revenue minus direct cost.
- **Gross Margin Percentage**: Gross margin amount divided by recognized revenue, expressed as a percentage.

## 8. Outstanding AR
Unpaid balance remaining on issued customer invoices (billed total minus amount paid where remaining balance is greater than zero), categorized into standard aging buckets: Current, 1–30 Days, 31–60 Days, 61–90 Days, and 90+ Days past due. Overdue receivables are any unpaid balances past their invoice due date.

## 9. Contract
Customer service, warranty, and annual maintenance contracts (AMC).
- **Active Contract**: A contract currently in force with active status.
- **Expiring Contract**: An active contract reaching its end date within 90 days or marked as pending renewal, tracked by annual contract value.

## 10. Inventory / Spares
Spare parts inventory tracked by SKU across warehouses:
- **Available Quantity**: Quantity on hand minus reserved quantity.
- **Inventory Valuation**: Quantity on hand multiplied by unit cost.
- **Stockout Risk**: Any spare part where available quantity is at or below its reorder point or safety stock threshold.

## 11. Open / Closed Ticket
Customer support and field-service tickets:
- **Open Ticket**: Any ticket currently open, in progress, escalated, or pending spare parts.
- **Closed Ticket**: Any ticket marked as resolved or closed.

## 12. SLA Status
Service ticket compliance measured against target resolution hours:
- **Within SLA**: Ticket resolved within its target SLA hours without breach.
- **At Risk**: Open ticket approaching its SLA target threshold (80% or more of target hours elapsed).
- **Breached**: Ticket whose resolution time exceeded target SLA hours or is flagged as SLA breached.
