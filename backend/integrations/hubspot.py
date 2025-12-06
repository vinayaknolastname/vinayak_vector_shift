# hubspot.py

import json
import secrets
from fastapi import Request, HTTPException
from fastapi.responses import HTMLResponse
import httpx
import asyncio
import requests
from urllib.parse import quote, unquote
from integrations.integration_item import IntegrationItem

from redis_client import add_key_value_redis, get_value_redis, delete_key_redis

"""
HubSpot OAuth Integration Setup Guide
=====================================

1. Create a HubSpot App:
   - Go to: https://developers.hubspot.com/
   - Sign in and click "Create app"
   - Fill in app name and details

2. Configure OAuth Settings:
   - Go to your app's "Auth" tab
   - Set Redirect URI to: http://localhost:8000/integrations/hubspot/oauth2callback
   - Add Required Scopes:
     * crm.objects.contacts.read
     * crm.objects.companies.read
     * crm.objects.deals.read
     * oauth

3. Get Your Credentials:
   - App ID: Found in app overview/settings
   - Client ID: Found in Auth tab
   - Client Secret: Found in Auth tab

4. Update the credentials below with your actual values
"""

APP_ID = 'XXX'
CLIENT_ID = 'XXX'
CLIENT_SECRET = 'XXX'
REDIRECT_URI = 'http://localhost:8000/integrations/hubspot/oauth2callback'
SCOPES = 'crm.objects.contacts.read crm.objects.companies.read crm.objects.deals.read oauth'

# HubSpot OAuth URLs
AUTHORIZATION_URL = 'https://app.hubspot.com/oauth/authorize'
TOKEN_URL = 'https://api.hubapi.com/oauth/v1/token'

async def authorize_hubspot(user_id, org_id):
    """Generate authorization URL and store state"""
    state_data = {
        'state': secrets.token_urlsafe(32),
        'user_id': user_id,
        'org_id': org_id
    }
    encoded_state = json.dumps(state_data)
    await add_key_value_redis(f'hubspot_state:{org_id}:{user_id}', encoded_state, expire=600)

    # URL encode the state parameter for the URL
    encoded_state_url = quote(encoded_state)
    
    # Build authorization URL with required parameters
    auth_params = [
        f'client_id={CLIENT_ID}',
        f'scope={SCOPES}',
        f'redirect_uri={quote(REDIRECT_URI)}',
        f'state={encoded_state_url}'
    ]
    
    # Add app_id if provided
    if APP_ID and APP_ID != 'your-app-id':
        auth_params.append(f'app_id={APP_ID}')
    
    auth_url = f'{AUTHORIZATION_URL}?{"&".join(auth_params)}'
    
    # Debug: Print the redirect URI being used
    print(f'DEBUG: Using redirect_uri: {REDIRECT_URI}')
    print(f'DEBUG: Authorization URL: {auth_url}')
    
    return auth_url

async def oauth2callback_hubspot(request: Request):
    """Handle OAuth callback and exchange code for tokens"""
    if request.query_params.get('error'):
        raise HTTPException(status_code=400, detail=request.query_params.get('error_description'))
    
    code = request.query_params.get('code')
    encoded_state = request.query_params.get('state')
    
    if not code or not encoded_state:
        raise HTTPException(status_code=400, detail='Missing code or state parameter')
    
    # Decode the state parameter
    decoded_state = unquote(encoded_state)
    state_data = json.loads(decoded_state)
    original_state = state_data.get('state')
    user_id = state_data.get('user_id')
    org_id = state_data.get('org_id')

    saved_state = await get_value_redis(f'hubspot_state:{org_id}:{user_id}')

    if not saved_state or original_state != json.loads(saved_state).get('state'):
        raise HTTPException(status_code=400, detail='State does not match.')

    # Exchange authorization code for tokens
    async with httpx.AsyncClient() as client:
        response, _ = await asyncio.gather(
            client.post(
                TOKEN_URL,
                data={
                    'grant_type': 'authorization_code',
                    'client_id': CLIENT_ID,
                    'client_secret': CLIENT_SECRET,
                    'redirect_uri': REDIRECT_URI,
                    'code': code,
                },
                headers={
                    'Content-Type': 'application/x-www-form-urlencoded',
                }
            ),
            delete_key_redis(f'hubspot_state:{org_id}:{user_id}'),
        )

    if response.status_code != 200:
        raise HTTPException(status_code=400, detail=f'Token exchange failed: {response.text}')

    token_data = response.json()
    await add_key_value_redis(f'hubspot_credentials:{org_id}:{user_id}', json.dumps(token_data), expire=600)
    
    close_window_script = """
    <html>
        <script>
            window.close();
        </script>
    </html>
    """
    return HTMLResponse(content=close_window_script)

async def get_hubspot_credentials(user_id, org_id):
    """Retrieve stored HubSpot credentials"""
    credentials = await get_value_redis(f'hubspot_credentials:{org_id}:{user_id}')
    if not credentials:
        raise HTTPException(status_code=400, detail='No credentials found.')
    credentials = json.loads(credentials)
    if not credentials:
        raise HTTPException(status_code=400, detail='No credentials found.')
    await delete_key_redis(f'hubspot_credentials:{org_id}:{user_id}')

    return credentials

def create_integration_item_metadata_object(
    response_json: dict,
    item_type: str,
    parent_id=None,
    parent_name=None
) -> IntegrationItem:
    """Create an IntegrationItem from HubSpot API response"""
    properties = response_json.get('properties', {})
    
    # Extract name based on item type
    name = None
    if item_type == 'Contact':
        # For contacts, try firstname+lastname, then name, then email
        firstname = properties.get('firstname', '')
        lastname = properties.get('lastname', '')
        if firstname or lastname:
            name = f"{firstname} {lastname}".strip()
        else:
            name = properties.get('name') or properties.get('email')
    elif item_type == 'Company':
        name = properties.get('name')
    elif item_type == 'Deal':
        name = properties.get('dealname')
    
    # Fallback to ID if no name found
    if not name:
        item_id = response_json.get('id', 'Unknown')
        name = f"{item_type} {item_id}"
    
    integration_item_metadata = IntegrationItem(
        id=response_json.get('id', None),
        name=name,
        type=item_type,
        parent_id=parent_id,
        parent_path_or_name=parent_name,
    )

    return integration_item_metadata

async def get_items_hubspot(credentials) -> list[IntegrationItem]:
    """Fetch HubSpot items (contacts, companies, deals) and return as IntegrationItem objects"""
    credentials = json.loads(credentials) if isinstance(credentials, str) else credentials
    access_token = credentials.get('access_token')
    
    if not access_token:
        raise HTTPException(status_code=400, detail='No access token found in credentials')
    
    list_of_integration_item_metadata = []
    base_url = 'https://api.hubapi.com'
    headers = {
        'Authorization': f'Bearer {access_token}',
        'Content-Type': 'application/json'
    }

    # Fetch Contacts
    try:
        contacts_url = f'{base_url}/crm/v3/objects/contacts'
        contacts_response = requests.get(contacts_url, headers=headers, params={'limit': 100})
        if contacts_response.status_code == 200:
            contacts_data = contacts_response.json()
            for contact in contacts_data.get('results', []):
                list_of_integration_item_metadata.append(
                    create_integration_item_metadata_object(contact, 'Contact')
                )
    except Exception as e:
        print(f'Error fetching contacts: {e}')

    # Fetch Companies
    try:
        companies_url = f'{base_url}/crm/v3/objects/companies'
        companies_response = requests.get(companies_url, headers=headers, params={'limit': 100})
        if companies_response.status_code == 200:
            companies_data = companies_response.json()
            for company in companies_data.get('results', []):
                list_of_integration_item_metadata.append(
                    create_integration_item_metadata_object(company, 'Company')
                )
    except Exception as e:
        print(f'Error fetching companies: {e}')

    # Fetch Deals
    try:
        deals_url = f'{base_url}/crm/v3/objects/deals'
        deals_response = requests.get(deals_url, headers=headers, params={'limit': 100})
        if deals_response.status_code == 200:
            deals_data = deals_response.json()
            for deal in deals_data.get('results', []):
                list_of_integration_item_metadata.append(
                    create_integration_item_metadata_object(deal, 'Deal')
                )
    except Exception as e:
        print(f'Error fetching deals: {e}')

    print(f'list_of_integration_item_metadata: {list_of_integration_item_metadata}')
    return list_of_integration_item_metadata