(require '[elle.list-append :as elle]
         '[jepsen.history :as h])

;; Both transactions read before appending to distinct lists. Only T1's
;; observation changes between the serial witness and the write skew.
(defn concurrent [seen-x]
  [{:process 0 :type :invoke :f :txn :value [[:r :y nil] [:append :x 1]]}
   {:process 1 :type :invoke :f :txn :value [[:r :x nil] [:append :y 2]]}
   {:process 0 :type :ok     :f :txn :value [[:r :y []] [:append :x 1]]}
   {:process 1 :type :ok     :f :txn :value [[:r :x seen-x] [:append :y 2]]}])

;; The read of y provides a dependency even when the x writer aborted.
(defn observed-append [outcome]
  [{:process 0 :type :invoke :f :txn :value [[:append :x 1]]}
   {:process 0 :type outcome :f :txn :value [[:append :x 1]]}
   {:process 1 :type :invoke :f :txn :value [[:append :y 2]]}
   {:process 1 :type :ok     :f :txn :value [[:append :y 2]]}
   {:process 1 :type :invoke :f :txn :value [[:r :x nil] [:r :y nil]]}
   {:process 1 :type :ok     :f :txn :value [[:r :x [1]] [:r :y [2]]]}])

(def cases
  [[:serial-order :serializable       (concurrent [1])         nil]
   [:write-skew   :serializable       (concurrent [])          :G2-item]
   [:write-skew   :snapshot-isolation (concurrent [])          nil]
   [:lost-reply   :read-committed     (observed-append :info)  nil]
   [:aborted-read :read-committed     (observed-append :fail)  :G1a]])

(defn check! [[label model events anomaly]]
  (when-not (some #(= :ok (:type %)) events)
    (throw (ex-info "Missing completed transaction" {:case label :model model})))
  (let [result (elle/check {:consistency-models [model]} (h/history events))]
    (when-not (if anomaly
                (and (false? (:valid? result))
                     (= [anomaly] (:anomaly-types result))
                     (seq (get-in result [:anomalies anomaly])))
                (true? (:valid? result)))
      (binding [*out* *err*]
        (prn {:case label :model model :expected anomaly :events events :result result}))
      (throw (ex-info "Unexpected Elle verdict" {:case label :model model})))
    label))

(try
  (println "Elle offline checks passed:" (count (mapv check! cases)))
  (finally (shutdown-agents)))
