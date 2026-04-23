
# 🏨 Pet Hostel - Your Pet's Second Home

A modern Django-based web application for managing pet boarding services. Pet Hostel offers a seamless experience for pet owners and powerful tools for administrators and staff.

🌐 **Live Demo:** [Pet Hostel Website](https://pethostel.pythonanywhere.com)

---

##  Features & Updates (2026)

- **Modern UI/UX:**
	- Fully redesigned home page and dashboard for a professional, mobile-friendly experience
	- Responsive layouts and improved navigation for all user roles
- **Stripe Payment Integration:**
	- Secure online payments for bookings (supports BDT)
- **PDF Receipts:**
	- Downloadable booking receipts with all details
- **Booking Calendar:**
	- Visual calendar for room availability and booking management
- **Role-based Dashboards:**
	- Separate views and quick actions for Admin, Staff, and Customers
- **Employee Management:**
	- Add, edit, and manage staff with roles and permissions
- **Customer Management:**
	- View all users, pets, and booking history
- **Room Management:**
	- Add/remove rooms, set categories (Normal, Standard, Premium), and update prices
- **Pet Profile Management:**
	- Owners can add multiple pets with details and photos
- **Notifications:**
	- Email notifications for booking confirmations and important updates
- **API Endpoints:**
	- RESTful API for bookings, rooms, and user data (for integration/automation)
- **Logging & Analytics:**
	- Admin dashboard with booking stats, logs, and analytics
- **Security:**
	- Login attempt lockout, CSRF protection, and secure password handling

---

## Technology Stack

- **Backend:** Django, Python
- **Frontend:** HTML5, CSS3, JavaScript
- **Database:** MySQL
- **PDF Generation:** ReportLab
- **Payments:** Stripe
- **Authentication:** Django's built-in auth system
- **Deployment:** PythonAnywhere

---

##  Project Structure

- `pet/` - Django project settings and root URLs
- `pethostel/` - Main app (models, views, serializers, templates)
- `static/` - Static files (CSS, JS, images)
- `assets/` - Additional images and assets
- `templates/` - HTML templates
- `migrations/` - Database migrations

---

## ⚡ Quick Start

1. Clone the repo and install requirements
2. Configure `.env` for secrets and Stripe keys
3. Run migrations: `python manage.py migrate`
4. Collect static files: `python manage.py collectstatic`
5. Create a superuser: `python manage.py createsuperuser`
6. Start the server: `python manage.py runserver`

---