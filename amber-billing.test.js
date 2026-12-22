const {test}=require('node:test');
const assert=require('node:assert/strict');
const {isAmberPrice,amberPrice,installAmberBilling}=require('./amber-billing');
const amber={id:'price_amber',lookup_key:'foxorox_amber_aggressive_monthly_v1',currency:'usd',unit_amount:79900,recurring:{interval:'month',interval_count:1},livemode:true};
const diamond={...amber,id:'price_diamond',lookup_key:'foxorox_diamond_monthly_v1',unit_amount:100000};
test('specific monthly price only',()=>{assert.equal(isAmberPrice(amber),true);assert.equal(isAmberPrice(diamond),false);assert.equal(isAmberPrice({...amber,unit_amount:799}),false);});
test('provisions 799 USD monthly exactly once',async()=>{let created=0,prices=[];const stripe={prices:{list:async()=>({data:prices}),create:async(a,o)=>{created++;assert.equal(a.unit_amount,79900);assert.equal(a.currency,'usd');assert.equal(a.recurring.interval,'month');assert.equal(o.idempotencyKey,amber.lookup_key);prices=[amber];return amber;}}};assert.equal(await amberPrice(stripe),amber.id);assert.equal(await amberPrice(stripe),amber.id);assert.equal(created,1);});
test('existing Diamond is compatible, duplicate Amber blocked, unauthenticated forbidden',async()=>{
 const handlers={};let existing=diamond,checkout=0;
 const app={post:(p,h)=>handlers[p]=h,get:(p,h)=>handlers[p]=h};
 const stripe={prices:{list:async()=>({data:[amber]}),retrieve:async()=>amber},customers:{list:async function*(){yield {id:'cus_1'}}},subscriptions:{list:async function*(){yield {status:'active',items:{data:[{price:existing}]}}}},checkout:{sessions:{create:async(a)=>{checkout++;assert.equal(a.line_items[0].price,amber.id);return {id:'cs_test',url:'https://example.com'}}}}};
 const auth={verifyIdToken:async()=>({uid:'u',email_verified:true,email:'example@example.com'})};
 installAmberBilling(app,auth,stripe);
 const req={get:k=>k==='origin'?'https://foxorox.com':k==='authorization'?'Bearer token':undefined};
 const response=()=>({code:200,body:null,set(){},status(code){this.code=code;return this},sendStatus(code){this.code=code;return this},json(body){this.body=body;return this}});
 let res=response();await handlers['/amber-checkout'](req,res);assert.equal(res.code,200);assert.equal(checkout,1);
 existing=amber;res=response();await handlers['/amber-checkout'](req,res);assert.equal(res.code,409);assert.equal(checkout,1);
 res=response();await handlers['/amber-checkout']({get:k=>k==='origin'?'https://foxorox.com':undefined},res);assert.equal(res.code,401);
});
