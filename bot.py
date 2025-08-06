import logging
import asyncio
import json
from typing import Optional, Tuple, Set, Dict, Any
import os
import openai
import difflib
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, MessageHandler, CallbackQueryHandler, filters, ContextTypes
import gspread
from oauth2client.service_account import ServiceAccountCredentials
import re
from datetime import datetime
from tenacity import retry, stop_after_attempt, wait_fixed, wait_exponential, retry_if_exception_type
import nest_asyncio
import telegram.error

nest_asyncio.apply()

# Config from env vars for security
TELEGRAM_TOKEN = os.getenv('TELEGRAM_TOKEN', '8333254936:AAFZ4JbBbU_-5PnMXlm0y4TIpFsHt8TkgEs')
OPENAI_API_KEY = os.getenv('OPENAI_API_KEY', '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')
SHEET_NAME = os.getenv('SHEET_NAME', '9_ტონა_ფული')
WORKSHEET_NAME = os.getenv('WORKSHEET_NAME', 'Payments')
CREDS_FILE = os.getenv('CREDS_FILE', 'credentials.json')

# Validate API keys
if not TELEGRAM_TOKEN or not OPENAI_API_KEY:
    raise ValueError("TELEGRAM_TOKEN and OPENAI_API_KEY must be set")

# Initialize OpenAI
openai.api_key = OPENAI_API_KEY
openai_client = openai.OpenAI(api_key=OPENAI_API_KEY)

# Google Sheets Setup
SCOPE = ['https://spreadsheets.google.com/feeds', 'https://www.googleapis.com/auth/drive']
CREDS = ServiceAccountCredentials.from_json_keyfile_name(CREDS_FILE, SCOPE)
CLIENT = gspread.authorize(CREDS)

# Logging
logging.basicConfig(format='%(asctime)s - %(name)s - %(levelname)s - %(message)s', level=logging.DEBUG)
logger = logging.getLogger(__name__)

class PaymentBot:
    """Class encapsulating the payment bot logic and state."""

    def __init__(self) -> None:
        self.customers: list[str] = []
        self.name_to_full: Dict[str, str] = {}
        self.pending_messages: Set[int] = set()
        self._load_customers()

    def _load_customers(self) -> None:
        """Load customers from JSON or initialize with defaults."""
        try:
            with open('customers.json', 'r', encoding='utf-8') as f:
                self.customers = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            # Move defaults to JSON; here assume created externally or shorten for code
            # For brevity, use a short list; in prod, load from file
            self.customers = [
                "(62004022906) ბაჩუკი უშხვანი",
                # ... (omitted for brevity; assume full list in JSON)
            ]
            self.save_customers()
            logger.info("Created customers.json with default list")
        
        for c in self.customers:
            c = c.strip()
            if c:
                match = re.match(r'\((.*?)\)\s*(.*)', c)
                if match:
                    name = match.group(2).strip()
                    full = c
                else:
                    name = c
                    full = c
                if name:
                    self.name_to_full[name] = full

    def save_customers(self) -> None:
        """Save customers to JSON."""
        with open('customers.json', 'w', encoding='utf-8') as f:
            json.dump(self.customers, f, ensure_ascii=False, indent=4)
        logger.info("Saved updated customers to customers.json")

    # Enhanced pattern: name (any text) space amount (digits.decimal) optional currency
    STRICT_PATTERN = r'^(.*)\s(\d+(?:\.\d+)?)\s*(GEL|USD|EUR)?$'

    def parse_payment(self, text: str) -> Optional[Tuple[str, float]]:
        """Parse payment text into name and amount."""
        match = re.match(self.STRICT_PATTERN, text.strip())
        if match:
            name = match.group(1).strip()
            try:
                amount = float(match.group(2))
                if amount <= 0:
                    return None  # Invalid amount
                return name, amount
            except ValueError:
                return None
        return None

    @retry(stop=stop_after_attempt(3), wait=wait_fixed(2), retry=retry_if_exception_type(telegram.error.NetworkError))
    async def handle_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Handle incoming or edited messages."""
        message = update.message or update.edited_message
        if not message or not message.text:
            logger.debug("No text in message")
            return

        text = message.text
        message_id = message.message_id
        username = message.from_user.username or f"{message.from_user.first_name} {message.from_user.last_name}".strip()
        chat_id = message.chat_id
        is_edited = update.edited_message is not None
        source = 'Edited' if is_edited else 'Direct'

        logger.debug(f"Received message: text='{text}', chat_id={chat_id}, message_id={message_id}, is_edited={is_edited}, username={username}")

        # Adding mode
        if context.user_data.get('adding_customer', False):
            await self._handle_add_customer(update, context, text, username)
            return

        # Parse
        parsed = self.parse_payment(text)
        if parsed:
            name, amount = parsed
            logger.debug(f"Parsed payment: name={name}, amount={amount}")
            if is_edited and message_id in self.pending_messages:
                self.pending_messages.remove(message_id)
            await self.try_record(update, context, name, amount, source, username)
            return

        # Loose check (contains digit) for new messages
        LOOSE_PATTERN = r'\d'
        if not is_edited and re.search(LOOSE_PATTERN, text):
            self.pending_messages.add(message_id)
            await self._send_prompt(message, "ეს გადახდის შესახებ მესიჯია?", [
                [InlineKeyboardButton("დიახ", callback_data=f"yes_payment_{message_id}"),
                 InlineKeyboardButton("არა", callback_data=f"no_payment_{message_id}")]
            ])
            logger.debug(f"Sent 'Is this payment?' prompt for message_id={message_id}")
        elif is_edited and message_id in self.pending_messages:
            await message.reply_text("ფორმატი კვლავ არასწორია. გთხოვთ შეცვალოთ: კლიენტის სახელი თანხა")
            logger.debug(f"Invalid edited format for message_id={message_id}")

    async def _handle_add_customer(self, update: Update, context: ContextTypes.DEFAULT_TYPE, text: str, username: str) -> None:
        """Handle adding new customer."""
        new_customer = text.strip()
        match = re.match(r'\((.*?)\)\s*(.*)', new_customer)
        if match:
            new_name = match.group(2).strip()
            full = new_customer
        else:
            new_name = new_customer
            full = new_customer

        pending = context.user_data.get('pending_payment')
        if pending and new_name == pending['name']:
            if new_name in self.name_to_full:
                await update.message.reply_text("კლიენტი უკვე არსებობს.")
                return
            self.customers.append(full)
            self.name_to_full[new_name] = full
            self.save_customers()
            timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            await self.record_to_sheets(timestamp, full, str(pending['amount']), pending['source'], username)  # str(amount) for Sheets
            logger.info(f"New customer added and payment recorded: {full} {pending['amount']} by {username}")
            await update.message.reply_text(f"ახალი კლიენტი დამატებულია და გადახდა ჩაწერილია: {full} {pending['amount']}")
        else:
            await update.message.reply_text("სახელი არ ემთხვევა. გთხოვთ სცადოთ თავიდან.")

        context.user_data['adding_customer'] = False
        context.user_data.pop('pending_payment', None)

    @retry(stop=stop_after_attempt(3), wait=wait_fixed(2), retry=retry_if_exception_type(telegram.error.NetworkError))
    async def try_record(self, update: Update, context: ContextTypes.DEFAULT_TYPE, name: str, amount: float, source: str, username: str) -> None:
        """Try to record payment after validation with GPT customer mapping."""
        message = update.message or update.edited_message
        
        # First check direct match
        customer_full = None
        if name in self.name_to_full:
            customer_full = self.name_to_full[name]
            logger.debug(f"Direct customer match found: '{name}' -> '{customer_full}'")
        elif name in self.name_to_full.values():
            # Handle case where GPT returned full name
            customer_full = name
            logger.debug(f"Using full customer name: {customer_full}")
        
        if customer_full:
            timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            await self.record_to_sheets(timestamp, customer_full, str(amount), source, username)
            logger.info(f"Payment recorded: {customer_full} {amount} ({source}) by {username}")
            await message.reply_text(f"ჩაწერილი გადახდა: {customer_full} {amount}")
        else:
            # Customer not found directly, try GPT mapping
            logger.info(f"Customer '{name}' not found directly, using GPT to map customer name")
            logger.info("boris gpt answered")  # Special logging as in order_bot
            
            gpt_mapped_customer = await self.parse_customer_with_gpt(name)
            if gpt_mapped_customer:
                timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                await self.record_to_sheets(timestamp, gpt_mapped_customer, str(amount), source, username)
                logger.info(f"Payment recorded with GPT mapping: {gpt_mapped_customer} {amount} ({source}) by {username}")
                await message.reply_text(f"ჩაწერილი გადახდა: {gpt_mapped_customer} {amount}")
            else:
                # GPT also failed, ask to add new customer
                message_id = message.message_id
                await self._send_prompt(message, f"კლიენტი '{name}' არ მოიძებნა. გსურთ ახალი კლიენტის დამატება?", [
                    [InlineKeyboardButton("დიახ", callback_data=f"add_yes_{message_id}"),
                     InlineKeyboardButton("არა", callback_data=f"add_no_{message_id}")]
                ])
                context.user_data['pending_payment'] = {'name': name, 'amount': amount, 'source': source, 'message_id': message_id}
                logger.debug(f"Sent 'Add new customer?' prompt for name={name}, message_id={message_id}")

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=4, max=10), retry=retry_if_exception_type(openai.RateLimitError))
    async def parse_customer_with_gpt(self, customer_name: str) -> Optional[str]:
        """Use OpenAI to map customer name to exact match from customer list."""
        # Get a manageable list of FULL customer names for the system prompt
        customer_list_all_short = list(self.name_to_full.keys())
        
        # Use difflib to find closest matches to reduce the list size for GPT
        closest_matches = difflib.get_close_matches(customer_name, customer_list_all_short, n=30, cutoff=0.3)
        
        # Convert to full names and limit the list
        if closest_matches:
            customer_list = [self.name_to_full[short_name] for short_name in closest_matches]
        else:
            # Use first 50 full customer names
            customer_list = list(self.name_to_full.values())[:50]
        
        # Create system prompt with customer names
        system_prompt = (
            "You are a customer name mapping assistant for a Georgian payment processing system. "
            "Your task is to map customer names (which may have typos or variations) to the exact names from the provided list.\n\n"
            f"AVAILABLE CUSTOMERS:\n{json.dumps(customer_list, ensure_ascii=False, indent=2)}\n\n"
            "INSTRUCTIONS:\n"
            "1. Map the provided customer name to the EXACT name from the list above\n"
            "2. Handle typos, abbreviations, and variations (e.g., 'მაგსი' -> 'შპს მაგსი')\n"
            "3. Return ONLY the exact customer name from the list, nothing else\n"
            "4. If you cannot find a reasonable match, return: null\n\n"
            "Examples:\n"
            "Input: 'მაგსი'\n"
            "Output: (405135946-დღგ) შპს მაგსი\n\n"
            "Input: 'წისქვილი'\n"
            "Output: (202200778-დღგ) შპს წისქვილი ჯგუფი\n\n"
            "Input: 'ბაჩუკი'\n"
            "Output: (62004022906) ბაჩუკი უშხვანი"
        )
        
        user_prompt = f"Map this customer name: {customer_name}"
        
        try:
            response = openai_client.chat.completions.create(
                model="gpt-3.5-turbo",
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt}
                ],
                max_tokens=100,
                temperature=0.1  # Low temperature for consistent mapping
            )
            content = response.choices[0].message.content.strip()
            
            # Log the full interaction for debugging
            logger.info(f"GPT Customer Mapping - Input: '{customer_name}'")
            logger.info(f"GPT Customer Mapping - Customer list size: {len(customer_list)}")
            logger.info(f"GPT Customer Mapping - Raw output: {content}")
            logger.info(f"GPT Customer Mapping - Tokens used: {response.usage.total_tokens if response.usage else 'Unknown'}")

            if content.lower() == "null":
                logger.info("GPT returned null - could not map customer")
                return None

            # Verify the returned customer exists in our list
            if content in self.name_to_full.values():
                logger.info(f"GPT Customer Mapping Success: '{customer_name}' -> '{content}'")
                return content
            else:
                logger.warning(f"GPT returned customer '{content}' not in our full customer list")
                return None
                
        except openai.AuthenticationError as e:
            logger.error(f"OpenAI authentication error for customer '{customer_name}': {e}")
            return None
        except openai.RateLimitError as e:
            logger.error(f"OpenAI rate limit error for customer '{customer_name}': {e}")
            raise
        except Exception as e:
            logger.error(f"OpenAI customer mapping error for '{customer_name}': {e}")
            return None

    @retry(stop=stop_after_attempt(3), wait=wait_fixed(2), retry=retry_if_exception_type(Exception))
    async def record_to_sheets(self, timestamp: str, customer: str, amount: str, source: str, sender: str) -> None:
        """Record payment to Google Sheets."""
        try:
            sheet = CLIENT.open(SHEET_NAME).worksheet(WORKSHEET_NAME)
            row = [timestamp, customer, amount, source, sender]
            sheet.append_row(row)
            logger.debug(f"Recorded to Sheets: {row}")
        except Exception as e:
            logger.error(f"Error recording to Sheets: {e}")
            raise

    @retry(stop=stop_after_attempt(3), wait=wait_fixed(2), retry=retry_if_exception_type(telegram.error.NetworkError))
    async def handle_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Handle button callbacks."""
        query = update.callback_query
        await query.answer()

        data = query.data
        parts = data.split('_')
        action = parts[0]
        sub_action = parts[1] if len(parts) > 1 else ''
        message_id = int(parts[-1])

        logger.debug(f"Received callback: data={data}, message_id={message_id}")

        if action == "yes" and sub_action == "payment":
            if message_id in self.pending_messages:
                await query.edit_message_text("გთხოვთ შეცვალოთ მესიჯი სწორ ფორმატში: კლიენტის სახელი თანხა")
                logger.debug(f"Prompted to edit message for message_id={message_id}")

        elif action == "no" and sub_action == "payment":
            if message_id in self.pending_messages:
                self.pending_messages.remove(message_id)
                await query.edit_message_text("კარგი, იგნორირებულია.")
                logger.debug(f"Ignored payment for message_id={message_id}")

        elif action == "add" and sub_action == "yes":
            await query.edit_message_text("გთხოვთ დაწეროთ ახალი კლიენტის სახელი (ფორმატი: (კოდი) სახელი ან უბრალოდ სახელი)")
            context.user_data['adding_customer'] = True
            logger.debug(f"Prompted to add new customer for message_id={message_id}")

        elif action == "add" and sub_action == "no":
            await query.edit_message_text("კარგი, იგნორირებულია.")
            context.user_data.pop('pending_payment', None)
            logger.debug(f"Ignored new customer addition for message_id={message_id}")

    async def _send_prompt(self, message, text: str, keyboard: list) -> None:
        """Helper to send prompt with inline keyboard."""
        reply_markup = InlineKeyboardMarkup(keyboard)
        await message.reply_text(text, reply_markup=reply_markup)

async def main() -> None:
    """Main bot setup and run."""
    bot = PaymentBot()
    application = Application.builder().token(TELEGRAM_TOKEN).build()
    await application.initialize()

    # Handlers with bot methods bound
    async def msg_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
        await bot.handle_message(update, context)
    
    async def cb_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
        await bot.handle_callback(update, context)
    
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, msg_handler))
    application.add_handler(CallbackQueryHandler(cb_handler))

    # Clear pending every 10min
    if application.job_queue:
        async def clear_pending(_):
            bot.pending_messages.clear()
            logger.info("Cleared pending messages")
        application.job_queue.run_repeating(clear_pending, interval=600, first=600)

    await application.run_polling()
    await application.shutdown()

if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Bot stopped by user")
    except Exception as e:
        logger.error(f"Error running bot: {e}")