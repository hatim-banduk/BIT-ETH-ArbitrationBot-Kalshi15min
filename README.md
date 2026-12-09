### DISCLAIMER: I am a Petroleum Engineering major. This is as much a learning project for me as it is a money project. Take all statements provided with a grain of salt.

### DISCLAIMER: This project is not finished nor profitable. If you run this as is, you will slowly lose money

This will either serve as a documentation for the journey of a profitable trading bot or a cautionary tale- time will tell 

Kalshi Crypto Market Overview: On Kalshi, there is a 15 minute market for Bitcoin and Etherium contracts, where a price threshold is selected. Buyers buy contracts of either YES or NO
for whether or not they believe the price will end above or below the threshold respectively. All contracts are between 0 to 100 cents and at any given time the contracts on the market 
represent the best ask price and supposedly represent the probability of a YES or NO outcome resolution. Thus, it becomes cheaper to buy a share of a lower probability outcome 
and vice versa. Upon resolution, all correct contracts go to 100 cents and incorrect contracts go to 0 cents. ((the resolution rules are more nuanced but this is the main idea).

Strategy Overview:
Convergence: Etherium and Bitcoin converge in their YES or NO result greater than 80% of the time. In the case where ETH + BIT + fees < 100 cents, under convergence conditions,
profit is guaranteed if you buy YES on one and NO on the other. Take for instance BIT at 70 cents YES, ETH at 25 cents NO, and 1 cent fee. If YES BIT and YES ETH, 30 cents is gained
on BIT and 25 cents is LOST on ETH and 1 cent in fees. Profit is 4 cents. If BIT NO and ETH NO, 70 cents is lost on BIT, and 75 cents is gained on ETH and 1 cent is lost in trading fees.
The total profit is again 4 cents. Both convergence conditions when ETH + BIT + fees < 100 cents
Divergence: Taking the example above. If, we are right about both cases, for example, BIT YES and ETH NO, we make 30 + 75 - 1 = 104 cents. If we are wrong about both cases,
for example, BIT NO and ETH YES, then -70 - 25 -1 = -96 cents. While it may seem as though the profitable convergence will outweigh the nonprofitable here, remember that the prior case is
also more profitable because it is more probable. In theory these two divergent cases should equal each other out.

| BTC | ETH | Result | P&L |
|-----|-----|--------|-----|
| YES | YES | +30 −25 −1 | +4¢ |
| NO  | NO  | −70 +75 −1 | +4¢ |
| YES | NO  | +30 +75 −1 | +104¢ |
| NO  | YES | −70 −25 −1 | −96¢ |

Current status: When put live, the bot was found to suffer from negligible slippage. However, data collection showed that almost all losses are accumulated during double wrong divergences, where
large losses were accumulated. What we did not account for is that, the conditions for divergence are also the conditions for arbitrage. Most arbitrage shots were made between the 60-40 range, where
the biggest arbitrage window is. Since the values are closer together, these conditions also are prime for divergence. We failed to account for the fact that while the marginal probability of divergence is
20%, the conditional probability for divergence given an arbitrage window is apparently much higher. The strategy must be adjusted accordingly to return positive EV. Additionally, it is unclear to us
why the double correct rate is lower than the double incorrect rate. Data analysis is in progress and changes should be made soon.
