
We have created a free tool to convert Magento data into OpenCart-compatible CSV format.
You can use this tool to convert your Products, Customers, and Orders data into CSV files that are ready to import into your OpenCart database via phpMyAdmin.

Once converted, you simply import the new CSV files into your OpenCart MySQL database using phpMyAdmin's Import tab — no premium plugin needed.

OpenCart does not provide a built-in option to import products, orders, or customers. Since most third-party import extensions are paid, we import the data directly into the OpenCart database by running the migration script. 

Please see the detailed instructions at: **https://firstwireapp.com/blog/magento-to-opencart-migration-free-tool/**


Please see the code and complete guide below.


### Step 1 — Install Python (one-time setup)
Python is the free program that runs the script. If you already have Python installed, skip to Step 2.

- Go to python.org/downloads in your web browser.
- Click the yellow "Download Python" button.
- Open the downloaded file and run the installer.

⚠ **Important:** On the first install screen, tick the box that says "Add Python to PATH" before clicking Install.

Click Install Now and wait for it to finish.

To check it worked, open your terminal (Command Prompt on Windows, Terminal on Mac) and type:

python --version

If you see a version number like "Python 3.12.0", you are ready for Step 2.


### Step 2 — Install the Required Add-ons
The script needs two free add-on packages to read Excel/CSV files. Open your terminal and type this single line:

pip install pandas openpyxl

Press Enter and wait a few seconds for it to finish. You only need to do this once.


### Step 3 — Save Your Files in One Folder
Download the Python script  magento_to_opencart.py  from the link provided to you.

Create a new folder on your Desktop (for example, "Magento-to-OpenCart"). Inside it, create another folder called "input" — this is where all your Magento export files will go.

Your folder structure should look like this:

Magento-to-OpenCart/
  magento_to_opencart.py
  input/
    magento_products.csv
    magento_customers.csv
    magento_orders.csv

-  input/magento_products.csv  — your Magento product export (if migrating products)

-  input/magento_customers.csv  — your Magento customer export (if migrating customers)

-  input/magento_orders.csv  — your Magento order export (if migrating orders)

You do not need all three files. Only include the ones you want to convert.


### Step 4 — Run the Script
1. Open your terminal.
2. Navigate to the folder you created. For example:

cd Desktop/Magento-to-OpenCart

3. Run the script by typing:

python magento_to_opencart.py

The script will automatically detect the file types and start converting. It will then ask you for a starting ID for each OpenCart table — this matters if you're importing into a database that already has existing data, so the new rows don't collide with existing primary keys.

Just press Enter on any prompt to use the default value of 1000, or type your own number:

- oc_product (product_id)  Starting ID for new products  

- oc_category (category_id)  Starting ID for new categories (built from each product's Categories path)  

- oc_manufacturer (manufacturer_id)  Starting ID for new manufacturers/brands  

- oc_product_option (option_id)  Starting ID for new product options — unused for Magento's simple-product export (see note below)  

- oc_product_option_value (option_value_id)  Starting ID for new option values — likewise unused  

- oc_customer (customer_id)  Starting ID for new customers  

- oc_address (address_id)  Starting ID for new customer addresses  

- oc_order (order_id)  Starting ID for new orders  

- oc_order_product (order_product_id)  Starting ID for new order line items  

- oc_order_total (order_total_id)  Starting ID for new order totals  

- oc_order_history (order_history_id)  Starting ID for new order history entries  

- oc_order_option (order_option_id)  Starting ID for new order option selections — likewise unused  


### Step 5 — Find Your Converted Files
Once the script finishes, it creates a new folder called "output" inside your project folder. Open it to find:

- oc_category.csv / oc_category_description.csv  Category hierarchy, built from each product's Categories path (parent → child); a product can belong to more than one category, unlike some other platforms  

- oc_manufacturer.csv  Brands, pulled from the manufacturer value packed inside each product's  additional_attributes  column  

- oc_product.csv  Your products, ready for OpenCart's  oc_product  table  

- oc_product_description.csv  Product names, descriptions, and meta tags  

- oc_product_image.csv  Product image references  

- oc_product_to_category.csv  Product-to-category links (every listed category, not just the leaf)  

- oc_customer.csv  Your customers, ready for OpenCart's  oc_customer  table  

- oc_address.csv  Customer addresses  

- oc_order.csv  Your orders, ready for OpenCart's  oc_order  table  

- oc_order_product.csv / oc_order_total.csv / oc_order_history.csv  Order line items (if a line-item source was available), totals, and status history  

Alongside  output/ , the script also creates a second folder called  output_for_extension/ :

-  opencart_products.csv  — one row per product, combining its ID, model/SKU, name, description, price, quantity, status, categories (comma-separated), main image, any additional images, and tags.
-  opencart_customers.csv  — one row per customer, with their ID, first/last name, email, telephone, status, and signup date.
-  opencart_orders.csv  — one row per order, with the customer's name and email, order total, status, date, and every line item combined into a single "products" column (e.g. "Product 1 (x3)"), so an order with several items still fits on one row.

**Note:** these files are informational only — importing them is completely optional. If you're following Step 7 (importing via phpMyAdmin), you don't need to touch this folder at all; it's only useful if you decide to use a paid import extension instead, or want the data in a simpler format for your own records.


### Step 6 — Upload Product Images
OpenCart never stores a full image URL in its database — it only stores a path relative to its own local  image/  folder (the same way OpenCart's built-in demo data uses  catalog/demo/canon_eos_5d_2.jpg ).

Magento product images come in two shapes: a full URL (if your export tool resolved them), or Magento's own bare relative path like  /1/2/1206470-01.jpg . For the second case, open the script and set  MAGENTO_MEDIA_BASE_URL  near the top of the Config section to your live store's  media/catalog/product  URL, e.g.:
   
MAGENTO_MEDIA_BASE_URL = "https://yourstore.com/media/catalog/product" 

The script downloads every Magento image for you automatically and saves it locally under:
   
output/images/catalog/magento/

**If you're using XAMPP (localhost)**

No FTP needed — just copy the folder directly on your own computer. Copy  output/images/catalog/magento/  so it ends up at:
   
C:\xampp\htdocs\magentoopencart\image\catalog\magento  

If that  magento  folder doesn't exist yet under  image\catalog\  in your project, just paste the whole folder there — Windows will create it.

**If your store is on a live/hosted server**

- Connect via FTP (FileZilla, WinSCP) or your hosting file manager (cPanel, Plesk).
- Find the  image/catalog/  folder inside your OpenCart install.
- Upload the entire  magento  folder from  output/images/catalog/magento/  into it.

Either way, the final path should be:  <opencart_root>/image/catalog/magento/<files> 


### Step 7 — Import Into OpenCart via phpMyAdmin
Unlike some platforms, OpenCart doesn't need a special import plugin — you import each CSV directly into its matching MySQL table using phpMyAdmin's Import tab (or a  LOAD DATA LOCAL INFILE  query).

Import order matters because of foreign keys. Follow this order:

1.  oc_category ,  oc_category_description 
2.  oc_manufacturer 
3.  oc_customer 
4.  oc_address 
5.  oc_product 
6.  oc_product_description ,  oc_product_image ,  oc_product_to_category 
7.  oc_order 
8.  oc_order_product ,  oc_order_total ,  oc_order_history 

For each file:
1. In phpMyAdmin, select the matching table (e.g.  oc_product  for  oc_product.csv ).
2. Click the Import tab at the top.
3. Choose the CSV file, set Format to CSV, and click Go.

**OR — Output for Extension**

The  output_for_extension  folder contains the CSV files required for importing data using third-party OpenCart import extensions. The following files are generated:

-  opencart_products.csv  – Product data
-  opencart_orders.csv  – Order data
-  opencart_customers.csv  – Customer data

These files can be used if you choose not to import the data directly into the OpenCart database. Instead, you can use any compatible third-party import extension to import the products, customers, and orders into OpenCart.


### Troubleshooting — Common Questions

Problem   Solution 

"python" is not recognized  Reinstall Python and make sure to tick "Add Python to PATH"  

"No module named pandas" Run:  pip install pandas openpyxl   
  
Input file not found / no CSV detected  Make sure your export files are directly inside the input folder next to the script, and that each is a valid .csv  

A file shows as UNRECOGNIZED in the log  The script couldn't match that file's column headers to a known type. Magento's export headers vary a lot depending on which admin screen/report you used — share the header row and the mapping can be adjusted.  

Images not showing after import  Make sure  MAGENTO_MEDIA_BASE_URL  is set (for bare-path images) and that you copied  output/images/catalog/magento/ into image/catalog/magento/ inside your OpenCart install — see Step 6. 

order_product  rows show 0 for  product_id , or  oc_order_product.csv  is empty/missing   Magento's standard order-grid export has no line-item data at all — this is expected (see Step 4). If you have a custom order-items report with an Items column, the script will use it; otherwise only order headers/totals convert.

country_id  /  zone_id  are 0 in  oc_address.csv / oc_order.csv   OpenCart stores country/state as numeric IDs, not text. Map the Country/State text values to the correct IDs from your OpenCart  oc_country / oc_zone  tables. 

Duplicate entry error on primary key (e.g.  product_id ,  customer_id ,  order_id )  This means the starting ID you entered — or the default of 1000 if you pressed Enter — already exists in that table. Check your existing table's highest ID (e.g. SELECT MAX(product_id) FROM oc_product; ) and re-run the script entering a higher starting number for that prompt. 

Confused about  output vs output_for_extension   output/  has the CSV files used in Step 7's phpMyAdmin import.  output_for_extension/ is a separate, optional, simplified export for paid import extensions — you don't need it for the phpMyAdmin method.  

### Quick Reference — Every Time You Run It

1. Open terminal in your project folder.
2. Type:  python magento_to_opencart.py 
3. Enter starting IDs when prompted (or press Enter to use 1000).
4. Find your results in the  output  folder.
5. Find your results in the  output_for_extension  folder.
6. Upload any downloaded images to  image/catalog/magento/  on your server.
7. Import each CSV into the matching OpenCart table via phpMyAdmin, in the order listed above.

That's it — no coding required. If you run into any issue not listed above, check the console log for details, or share a sample of your export file's header row so the column mapping can be adjusted.

At FirstWire, we can do the complete migration and make sure that your new OpenCart store is set up properly and optimized for Design, User Experience, Performance, SEO and CRO.

Please Contact Us for a custom proposal at https://firstwireapp.com/get-a-quotation/

You can also check our OpenCart Services at https://firstwireapp.com/e-commerce/opencart/
